#!/usr/bin/env python3
# BOSS speed upgrade patch (Dec 13, 2026). Applies targeted replacements to engine.py; asserts each anchor matches once.
import re, sys
P = "/workspace/boss/engine.py"
src = open(P).read()

def rep(old, new, count=1):
    global src
    n = src.count(old)
    if n != count:
        sys.exit(f"anchor count {n} != {count}: {old[:80]!r}")
    src = src.replace(old, new)

def rep_block(start, end, new):
    """Replace from the line starting with 'start' up to (not including) the line starting with 'end'."""
    global src
    i = src.index(start)
    j = src.index(end, i)
    src = src[:i] + new + src[j:]

rep("import csv, json, math, os, re, sqlite3, sys, threading, time, traceback, urllib.request\n",
    "import csv, json, math, os, re, sqlite3, sys, threading, time, traceback, urllib.request, urllib.error\n"
    "import asyncio, ctypes, gzip, http.client, select, struct\n")
rep('"model_interval_s": 15,', '"model_interval_s": 1,')
rep('"screener_max_age_s": 5,', '"screener_max_age_s": 2,')
rep('''    "screener_url": "http://127.0.0.1:8765",
}''', '''    "screener_url": "http://127.0.0.1:8765",
    # speed upgrade (Dec 13, 2026)
    "model_min_gap_s": 0.25, "log_every_s": 15, "kalshi_max_rps": 6.0, "kalshi_book_poll_s": 1.0,
    "kalshi_trades_poll_s": 2.0, "kalshi_live_poll_s": 1.0, "kalshi_markets_poll_s": 5.0,
    "vol_window_s": 60, "vol_halflife_s": 15, "vol_floor_frac": 0.5, "coinbase_ws": True, "lat_red_ms": 1000,
}''')

# ---------------------------------------------------------------- Kalshi client: keep-alive + token bucket + 429 backoff
rep('''def read_json_file(p):''', '''KHOST = "api.elections.kalshi.com"
_KTL = threading.local()
KRL = threading.Lock()
KR = {"tokens": 6.0, "t": time.time(), "backoff_until": 0.0, "backoff": 0.0, "n": 0, "n429": 0,
      "win": deque(maxlen=4000), "remaining": None, "limit": None, "last_429": None}


class Http429(Exception):
    pass


def _ktake():
    while True:
        with KRL:
            now = time.time()
            rate = float(CFG["kalshi_max_rps"])
            KR["tokens"] = min(rate, KR["tokens"] + (now - KR["t"]) * rate)
            KR["t"] = now
            wait = KR["backoff_until"] - now
            if wait <= 0 and KR["tokens"] >= 1:
                KR["tokens"] -= 1
                KR["n"] += 1
                KR["win"].append(now)
                return
            if wait <= 0:
                wait = (1 - KR["tokens"]) / rate
        time.sleep(min(max(wait, 0.01), 1.0))


def kget(path, timeout=6):
    """GET Kalshi's PUBLIC trade-api v2 (read-only, no keys) on a per-thread keep-alive HTTPS connection.
    Client-side token bucket (CFG kalshi_max_rps requests/s) and exponential backoff on HTTP 429
    (docs.kalshi.com/getting_started/rate_limits: token buckets, 10 tokens/request default, Basic read budget 200 tokens/s,
    no Retry-After on 429 - apply exponential backoff). Also slows down when X-RateLimit-Remaining runs low."""
    _ktake()
    url = "/trade-api/v2" + path
    for attempt in (0, 1):
        conn = getattr(_KTL, "c", None)
        if conn is None:
            conn = http.client.HTTPSConnection(KHOST, timeout=timeout)
            _KTL.c = conn
        try:
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
            conn.request("GET", url, headers={**UA, "Accept-Encoding": "gzip", "Connection": "keep-alive"})
            r = conn.getresponse()
            body = r.read()
        except (http.client.HTTPException, OSError):
            try:
                conn.close()
            except Exception:
                pass
            _KTL.c = None
            if attempt:
                raise
            continue
        if (r.getheader("Content-Encoding") or "").lower() == "gzip":
            body = gzip.decompress(body)
        now = time.time()
        rem, lim, rst = r.getheader("X-RateLimit-Remaining"), r.getheader("X-RateLimit-Limit"), r.getheader("X-RateLimit-Reset")
        with KRL:
            if lim:
                KR["limit"] = fnum(lim)
            if rem is not None:
                KR["remaining"] = fnum(rem)
                if (fnum(rem) or 0) < 120:
                    KR["backoff_until"] = max(KR["backoff_until"], now + min(2.0, fnum(rst) or 0.5))
            if r.status == 429:
                KR["n429"] += 1
                KR["last_429"] = now
                KR["backoff"] = min(30.0, KR["backoff"] * 2 if KR["backoff"] else 1.0)
                KR["backoff_until"] = now + KR["backoff"]
            elif r.status < 400:
                KR["backoff"] = 0.0
        if r.status == 429:
            raise Http429(f"Kalshi HTTP 429 on {path[:60]} - backing off {KR['backoff']:.0f}s")
        if r.status >= 400:
            raise urllib.error.HTTPError(url, r.status, body[:200].decode("utf-8", "replace"), None, None)
        if (r.getheader("Connection") or "").lower() == "close":
            conn.close()
            _KTL.c = None
        return json.loads(body)


def kalshi_rate_summary():
    now = time.time()
    with KRL:
        n60 = sum(1 for t in KR["win"] if now - t <= 60)
        return {"req_per_s_60s": round(n60 / 60.0, 2), "client_cap_rps": CFG["kalshi_max_rps"], "n_429": KR["n429"],
                "last_429_phx": phx_str(KR["last_429"]) if KR["last_429"] else None, "backoff_s": KR["backoff"],
                "x_ratelimit_remaining": KR["remaining"], "x_ratelimit_limit": KR["limit"],
                "source": "https://docs.kalshi.com/getting_started/rate_limits"}


def read_json_file(p):''')
n = src.count('get_json(f"{KALSHI}')
src = src.replace('get_json(f"{KALSHI}', 'kget(f"')
print("kalshi calls rewired:", n)

# ---------------------------------------------------------------- shared state
rep('''    "sources": {}, "model": None, "ld_t": 0.0, "ld_seeded": None, "started": time.time(), "beat": {},
}
W = {"ticker": None}''', '''    "sources": {}, "model": None, "ld_t": 0.0, "ld_seeded": None, "started": time.time(), "beat": {},
    "raw_hist": deque(maxlen=20000), "raw_sec": {}, "raw_t": 0.0, "raw_recv": 0.0, "raw_src": "none", "kparts": {},
    "sflow": None, "official_secs": set(), "brti_via": "none", "ws_recv": 0.0,
}
W = {"ticker": None}
MODEL_EV = threading.Event()          # set by any new price/quote -> immediate recompute (throttled to model_min_gap_s)
PUBC = threading.Condition()          # SSE publish
PUB = {"ver": 0, "data": b""}
LAT = deque(maxlen=20000)             # (ts, data_age_ms, compute_ms, serialize_ms, brti_age_ms, spot_age_ms, total_ms)
CLAT = deque(maxlen=20000)            # browser samples (ts, wire_ms, render_ms, e2e_ms)
EVT = {"v": 0}                        # bumps on every event/trade change (cache invalidation)
_CACHE = {}


def cached(key, maxage, fn):
    now = time.time()
    c = _CACHE.get(key)
    if c and c[0] == EVT["v"] and now - c[1] < maxage:
        return c[2]
    v = fn()
    _CACHE[key] = (EVT["v"], now, v)
    return v''')

rep('''def hist_since(t0, t1=None):
    with L:
        return [p for p in S["hist"] if p[0] >= t0 and (t1 is None or p[0] <= t1)]''', '''def hist_append_official(points):
    """Incremental: append only official 1s points newer than the newest one held (no rebuild)."""
    pts = sorted((t, p) for t, p in points if t and p)
    if not pts:
        return 0
    n = 0
    with L:
        h = S["hist"]
        last = int(h[-1][0]) if h else 0
        off = S["official_secs"]
        for t, p in pts:
            if int(t) <= last:
                continue
            h.append((t, p))
            last = int(t)
            n += 1
            S["minute_closes"][int(t // 60)] = p
            off.add(int(t))
        if len(off) > 12000:
            S["official_secs"] = set(sorted(off)[-9000:])
        if n and len(S["minute_closes"]) > 400:
            for k in sorted(S["minute_closes"])[:-300]:
                del S["minute_closes"][k]
    return n


def hist_since(t0, t1=None):
    """History is time-sorted: scan backwards from the newest point (O(window), not O(9000))."""
    out = []
    with L:
        for p in reversed(S["hist"]):
            if p[0] < t0:
                break
            if t1 is None or p[0] <= t1:
                out.append(p)
    out.reverse()
    return out''')

# ---------------------------------------------------------------- raw spot reference
rep_block("def raw_sample_once():", "def fee_refresh():", '''def add_raw(t, v, src):
    """Append one spot-reference sample (t = source timestamp). Keeps a per-second last-value map (O(1) lookups)."""
    if not t or not v:
        return False
    with L:
        rh = S["raw_hist"]
        if rh and t <= rh[-1][0]:
            return False
        rh.append((t, v))
        rs = S["raw_sec"]
        rs[int(t)] = v
        if len(rs) > 1500:
            for k in list(rs)[:len(rs) - 1200]:
                del rs[k]
        S["raw_t"], S["raw_src"], S["raw_recv"] = t, src, time.time()
    return True


def raw_sample_once():
    """Fallback spot sampler (1s): only used if neither the Coinbase WebSocket nor screener flow.json produced a sample for 2s."""
    now = time.time()
    with L:
        last = S["raw_recv"]
    if now - last <= 2.0:
        return
    try:
        d = get_json("https://api.exchange.coinbase.com/products/BTC-USD/ticker", 4)
        v = _mid(d.get("bid"), d.get("ask"))
        if v and add_raw(min(now, parse_ts(d.get("time")) or now), v, "Coinbase REST ticker (fallback)"):
            src_set("raw_spot_ref", True, "Coinbase REST ticker (fallback - WebSocket and flow.json stale)")
            MODEL_EV.set()
    except Exception as ex:
        src_set("raw_spot_ref", False, repr(ex))


def _per_sec(rs, s0, s1):
    """Forward-filled per-second values (last sample inside each second) for integer seconds s0..s1 (inclusive)."""
    cur = None
    for k in range(s0 - 1, s0 - 181, -1):
        v = rs.get(k)
        if v is not None:
            cur = v
            break
    out = {}
    for sec in range(s0, s1 + 1):
        v = rs.get(sec)
        if v is not None:
            cur = v
        if cur is not None:
            out[sec] = cur
    return out


def raw_state():
    """Returns dict(raw=estimated raw BRTI now, basis, rs=per-second spot map) or None.
    Kalshi's live_data value is the rolling 60s average of BRTI, so raw ~= Coinbase mid + basis where the
    basis makes the 60s mean of (Coinbase + basis) equal the published 60s average. Basis is re-estimated once per
    new official second (EMA alpha 0.015/s, the same ~70s time constant as before)."""
    with L:
        rs = dict(S["raw_sec"])
        rl = S["raw_hist"][-1] if S["raw_hist"] else None
        h = S["hist"][-1] if S["hist"] else None
        upd = h is not None and S.get("basis_sec") != int(h[0])
    if not rl or not h:
        return None
    tl = int(h[0])
    if upd:
        ps = _per_sec(rs, tl - 59, tl)
        if len(ps) >= 40:
            b = h[1] - sum(ps.values()) / len(ps)
            with L:
                pb = S.get("basis")
                S["basis"] = b if pb is None else 0.985 * pb + 0.015 * b
                S["basis_sec"] = tl
    with L:
        basis = S.get("basis")
    if basis is None:
        return None
    return {"raw": rl[1] + basis, "basis": basis, "rs": rs, "t": rl[0]}


''')

rep_block("def price_once():", "def _mid(bid, ask):", '''def _set_brti():
    with L:
        last = S["hist"][-1] if S["hist"] else None
        if last:
            S["brti"], S["brti_t"] = last[1], last[0]
            S["brti_src"] = "official Kalshi live_data (CF Benchmarks BRTI) 1s series" + (
                " via btc15-screener chart.json (read-only, inotify)" if S.get("brti_via") == "chart" else ", direct (Kalshi public live_data)")


def official_add(points, via):
    n = hist_append_official(points)
    if n:
        with L:
            S["brti_via"] = via
        _set_brti()
        MODEL_EV.set()
    return n


def price_once():
    """ONE official BRTI series (Kalshi live_data = rolling 60s average of CF BRTI, 1-second points).
    Primary: screener chart.json, pushed by the inotify watcher (screener_watch). If the newest official point is older than
    screener_max_age_s (2s), poll Kalshi public live_data directly (at most every kalshi_live_poll_s).
    Last-resort current value = BOSS exchange composite (never plotted)."""
    now = time.time()
    with L:
        mk = S["market"]
        ev = mk["event_ticker"] if mk else S.get("last_event")
        if mk:
            S["last_event"] = ev
        ld_due = now - S["ld_t"] >= CFG["kalshi_live_poll_s"]
        last = S["hist"][-1] if S["hist"] else None
    age = now - last[0] if last else 1e9
    if ev and ld_due and age > CFG["screener_max_age_s"]:
        with L:
            S["ld_t"] = now
        try:
            lp = live_data_points(ev)
            n = official_add(lp[-180:], "direct")
            src_set("kalshi_live_data", bool(lp), f"direct poll (newest official point was {age:.1f}s old > {CFG['screener_max_age_s']}s): +{n} pts")
        except Exception as ex:
            src_set("kalshi_live_data", False, repr(ex))
    with L:
        last = S["hist"][-1] if S["hist"] else None
    if last and now - last[0] <= CFG["stale_after_s"] * 3:
        return
    with L:
        comp, ct = S["composite"], S["composite_t"]
    if comp and now - ct <= 25:
        with L:
            S["brti"], S["brti_t"] = comp, ct
            S["brti_src"] = "BOSS composite (median of Coinbase/Kraken/Bitstamp/Gemini mids) - BRTI proxy, not plotted"


''')

# ---------------------------------------------------------------- screener watcher + Coinbase WS + split Kalshi polling
rep_block("def market_once():", "# ----------------------------------------------------------------------------- data: regime", '''IN_CLOSE_WRITE, IN_MOVED_TO = 0x00000008, 0x00000080
SCR = {"method": "starting", "updates": {}, "reads": 0, "errors": 0, "read_lag": {}}


def _read_json_retry(p, tries=8):
    """Read a JSON file another process may be rewriting; retry briefly on a partial/invalid read."""
    err = None
    for _ in range(tries):
        try:
            with open(p, "rb") as f:
                b = f.read()
            if b:
                return json.loads(b)
            err = ValueError("empty file")
        except (ValueError, OSError) as e:
            err = e
        time.sleep(0.02)
    raise err


def on_chart():
    ch = _read_json_retry(CFG["screener_chart_file"])
    ts, br = ch.get("t") or [], ch.get("brti") or []
    n = official_add([(fnum(t), fnum(p)) for t, p in zip(ts[-120:], br[-120:])], "chart")
    cupd = parse_ts(ch.get("updated_at")) or 0
    src_set("screener_chart", time.time() - cupd <= 15, f"chart.json via {SCR['method'].split(' ')[0]}: +{n} pts, file age {time.time() - cupd:.1f}s")


def on_flow():
    fl = _read_json_retry(CFG["screener_flow_file"])
    now = time.time()
    t = fnum(fl.get("t")) or parse_ts(fl.get("updated_at")) or 0
    pr = fl.get("price") or {}
    cb = fnum((pr.get("mids") or {}).get("coinbase")) or fnum(pr.get("coinbase_mid"))
    with L:
        ws_live = now - S["ws_recv"] <= 2.0
    if cb and not ws_live and now - t <= 4 and add_raw(min(t, now), cb, "screener flow.json Coinbase mid (read-only, inotify)"):
        src_set("raw_spot_ref", True, "screener flow.json Coinbase mid (read-only)")
        MODEL_EV.set()
    sc, it = fl.get("scores") or {}, fl.get("interp") or {}
    if now - t <= 20 and sc.get("bull") is not None:
        sf = {"bias": (fnum(sc.get("bull")) or 0) / 100 - (fnum(sc.get("bear")) or 0) / 100,
              "headline": it.get("headline") or it.get("condition"), "strength": fnum(it.get("strength")), "t": t}
        with L:
            S["sflow"] = sf
        src_set("screener_flow", True, f"age {now - t:.1f}s: {sf['headline']}")
    else:
        src_set("screener_flow", False, f"stale ({now - t:.0f}s)")


def on_state():
    if time.time() - SCR.get("state_parsed", 0) < 5:
        return
    st = _read_json_retry(CFG["screener_state_file"])
    w = st.get("window") or {}
    spot, ssrc = fnum(w.get("spot")), (w.get("spot_source") or "")
    src_set("screener_brti", bool(spot) and "official" in ssrc.lower(), f"state.json spot; {ssrc}")
    SCR["state_parsed"] = time.time()


def screener_watch():
    """Watch the screener's data dir with inotify (fallback: 25 ms mtime poll). Read-only; never writes there.
    The screener writes tmp + rename, so IN_MOVED_TO fires once per complete file; IN_CLOSE_WRITE covers in-place writers."""
    d = os.path.dirname(CFG["screener_chart_file"])
    handlers = {os.path.basename(CFG["screener_flow_file"]): on_flow, os.path.basename(CFG["screener_chart_file"]): on_chart,
                os.path.basename(CFG["screener_state_file"]): on_state}
    fd = None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        fd = libc.inotify_init1(0o4000 | 0o2000000)  # IN_NONBLOCK | IN_CLOEXEC
        if fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1 failed")
        if libc.inotify_add_watch(fd, d.encode(), IN_CLOSE_WRITE | IN_MOVED_TO) < 0:
            raise OSError(ctypes.get_errno(), "inotify_add_watch failed")
        SCR["method"] = "inotify (IN_MOVED_TO|IN_CLOSE_WRITE on the data dir)"
    except Exception as e:
        if fd is not None and fd >= 0:
            os.close(fd)
        fd = None
        SCR["method"] = f"mtime watcher 25ms (inotify unavailable: {e!r})"[:140]
    log(f"screener watcher: {SCR['method']} on {d} (read-only)")
    last_run, mt = {}, {}

    def run(nm):
        p = os.path.join(d, nm)
        try:
            m = os.stat(p).st_mtime
            if SCR["updates"].get(nm) is None or SCR["updates"][nm][-1] != m:
                SCR["updates"].setdefault(nm, deque(maxlen=300)).append(m)
                SCR["read_lag"].setdefault(nm, deque(maxlen=300)).append((time.time() - m) * 1000)
            handlers[nm]()
            SCR["reads"] += 1
        except Exception as ex:
            SCR["errors"] += 1
            src_set("screener_watch", False, f"{nm}: {ex!r}")
        last_run[nm] = time.time()
    for nm in handlers:
        run(nm)
    while True:
        fired = []
        if fd is not None:
            r, _, _ = select.select([fd], [], [], 0.5)
            if r:
                try:
                    buf = os.read(fd, 65536)
                except BlockingIOError:
                    buf = b""
                i = 0
                while i + 16 <= len(buf):
                    _wd, _mask, _ck, ln = struct.unpack_from("iIII", buf, i)
                    nm = buf[i + 16:i + 16 + ln].split(b"\\0", 1)[0].decode("utf-8", "ignore")
                    i += 16 + ln
                    if nm in handlers and nm not in fired:
                        fired.append(nm)
        else:
            time.sleep(0.025)
            for nm in handlers:
                try:
                    m = os.stat(os.path.join(d, nm)).st_mtime_ns
                except OSError:
                    continue
                if mt.get(nm) != m:
                    mt[nm] = m
                    fired.append(nm)
        now = time.time()
        for nm in handlers:  # safety net: re-read anything not seen for 5s (lost watch, rotated dir)
            if nm not in fired and now - last_run.get(nm, 0) > 5:
                fired.append(nm)
        for nm in fired:
            run(nm)
        with L:
            S["beat"]["screener_watch"] = time.time()


def screener_summary():
    out = {"method": SCR["method"], "reads": SCR["reads"], "errors": SCR["errors"], "files": {}}
    for nm, dq in list(SCR["updates"].items()):
        v = list(dq)
        iv = sorted(b - a for a, b in zip(v, v[1:]) if b > a)
        lag = sorted(SCR["read_lag"].get(nm) or [])
        out["files"][nm] = {"updates_seen": len(v), "median_interval_s": round(iv[len(iv) // 2], 3) if iv else None,
                            "min_interval_s": round(iv[0], 3) if iv else None,
                            "median_read_lag_ms": round(lag[len(lag) // 2], 1) if lag else None}
    return out


def coinbase_ws():
    """Coinbase Exchange public WebSocket ticker (BTC-USD best bid/ask on every trade). Read-only, no keys.
    Feeds the raw-spot reference (raw BRTI ~= Coinbase mid + basis) with exchange timestamps."""
    try:
        import websockets
    except Exception as e:
        src_set("coinbase_ws", False, f"websockets module missing: {e!r}")
        return

    async def run():
        back = 1.0
        while True:
            try:
                async with websockets.connect("wss://ws-feed.exchange.coinbase.com", open_timeout=10, ping_interval=20,
                                              max_size=2 ** 20) as ws:
                    await ws.send(json.dumps({"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["ticker"]}))
                    back = 1.0
                    while True:
                        d = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
                        ty = d.get("type")
                        if ty == "error":
                            raise ConnectionError(str(d)[:150])
                        if ty != "ticker":
                            continue
                        b, a = fnum(d.get("best_bid")), fnum(d.get("best_ask"))
                        if not (a and b):
                            continue
                        now = time.time()
                        ts = parse_ts(d.get("time")) or now
                        if add_raw(min(ts, now), (a + b) / 2, "Coinbase WebSocket ticker"):
                            with L:
                                S["ws_recv"] = now
                                S["ws_n"] = S.get("ws_n", 0) + 1
                            MODEL_EV.set()
                        if now - S["sources"].get("coinbase_ws", {}).get("t", 0) > 5:
                            src_set("coinbase_ws", True, f"live; exchange-to-box {max(0.0, now - ts) * 1000:.0f} ms")
            except Exception as ex:
                src_set("coinbase_ws", False, f"reconnecting in {back:.0f}s: {ex!r}")
                await asyncio.sleep(back)
                back = min(30.0, back * 2)
    asyncio.run(run())


def _flow_combine(now):
    with L:
        kp = dict(S["kparts"])
        sflow = S["sflow"]
    if sflow and now - sflow["t"] > 20:
        sflow = None
    tr = kp.get("trade_imb") if now - kp.get("trade_t", 0) <= 15 else None
    bk = kp.get("book_imb") if now - kp.get("book_t", 0) <= 15 else None
    parts, wsum, e = {}, 0.0, 0.0
    for key, val, wt in (("spot_futures", sflow["bias"] if sflow else None, 0.5), ("kalshi_taker", tr, 0.3), ("kalshi_book", bk, 0.2)):
        if val is not None:
            parts[key] = round(val, 3)
            e += wt * val
            wsum += wt
    edge = e / wsum if wsum else 0.0
    side = "BUYERS" if edge > 0.05 else ("SELLERS" if edge < -0.05 else "BALANCED")
    strength = int(round(100 * min(1.0, abs(edge) / 0.5)))
    detail = "; ".join(filter(None, [sflow["headline"] if sflow else None, kp.get("trade_detail"), kp.get("book_detail")]))
    with L:
        S["flow"] = {"edge": edge, "side": side, "strength": strength, "detail": detail, "parts": parts}


def markets_once():
    """Market identity (ticker/strike/open/close). The list endpoint is CDN-cached (Cache-Control max-age=15), so it is
    polled every kalshi_markets_poll_s, or every second while no live market/strike is known (rollover). Live bid/ask come
    from the uncached orderbook (book_once)."""
    now = time.time()
    with L:
        cur = S["market"]
        due = now - S.get("mkts_t", 0) >= CFG["kalshi_markets_poll_s"]
    need = cur is None or now >= cur["close"] or not cur.get("strike")
    if not (due or need):
        return
    with L:
        S["mkts_t"] = now
    try:
        d = kget(f"/markets?series_ticker={CFG['series']}&status=open&limit=100", 8)
        src_set("kalshi_markets", True, f"{len(d.get('markets') or [])} open markets")
    except Exception as e:
        src_set("kalshi_markets", False, repr(e))
        return
    live, upcoming = [], []
    for m in d.get("markets") or []:
        o, c = parse_ts(m.get("open_time")), parse_ts(m.get("close_time"))
        if not o or not c:
            continue
        if o <= now < c:
            live.append((c, m))
        elif o > now:
            upcoming.append((o, m))
    upcoming.sort(key=lambda z: z[0])
    nxt = {"ticker": upcoming[0][1].get("ticker"), "open": upcoming[0][0]} if upcoming else None
    if not live:
        with L:
            S["market"], S["market_t"], S["next_market"] = None, now, nxt
            S["market_note"] = "NO MARKET - Kalshi lists no live KXBTC15M market for this slot (listing gap). Waiting."
        return
    live.sort(key=lambda z: z[0])
    m = live[0][1]
    tk = m.get("ticker")
    strike, ssrc = strike_of(m)
    if not strike:
        try:
            m2 = kget(f"/markets/{tk}", 6).get("market") or {}
            s2, ss2 = strike_of(m2)
            if s2:
                strike, ssrc, m = s2, ss2, {**m, **m2}
        except Exception as e:
            src_set("kalshi_market", False, repr(e))
    stype = (m.get("strike_type") or "greater_or_equal").lower()
    mk = {
        "ticker": tk, "event_ticker": m.get("event_ticker"), "title": m.get("title"), "strike": strike,
        "strike_src": ssrc, "strike_type": stype, "yes_above": stype not in ("less", "less_or_equal"),
        "open": parse_ts(m.get("open_time")), "close": parse_ts(m.get("close_time")), "status": m.get("status"),
        "yes_bid": fnum(m.get("yes_bid_dollars")), "yes_ask": fnum(m.get("yes_ask_dollars")),
        "no_bid": fnum(m.get("no_bid_dollars")), "no_ask": fnum(m.get("no_ask_dollars")),
        "last": fnum(m.get("last_price_dollars")), "volume": fnum(m.get("volume_fp")),
        "yes_sub_title": m.get("yes_sub_title"), "quote_src": "markets list (CDN-cached)", "quote_t": now,
    }
    with L:
        cur = S["market"]
        if cur and cur["ticker"] == tk and now - S.get("book_t", 0) <= 5:
            for k in ("yes_bid", "yes_ask", "no_bid", "no_ask", "quote_src", "quote_t"):
                mk[k] = cur.get(k)
        new_tk = not cur or cur["ticker"] != tk
        S["market"], S["market_t"], S["next_market"] = mk, now, nxt
        S["market_note"] = "LIVE"
        need_seed = S["ld_seeded"] is None
    if new_tk:
        MODEL_EV.set()
    if need_seed and mk["event_ticker"]:
        seed_live_data(mk["event_ticker"])


def book_once():
    """Live YES/NO bid/ask + top-5 imbalance from the (uncached) Kalshi public orderbook, every kalshi_book_poll_s."""
    with L:
        mk = S["market"]
    if not mk or time.time() >= mk["close"]:
        return
    tk = mk["ticker"]
    t0 = time.time()
    try:
        ob = kget(f"/markets/{tk}/orderbook", 4).get("orderbook_fp") or {}
    except Exception as e:
        src_set("kalshi_orderbook", False, repr(e))
        return
    yb = sorted([(fnum(p), fnum(s)) for p, s in (ob.get("yes_dollars") or []) if fnum(p)], reverse=True)
    nb = sorted([(fnum(p), fnum(s)) for p, s in (ob.get("no_dollars") or []) if fnum(p)], reverse=True)
    ybid = yb[0][0] if yb else None
    nbid = nb[0][0] if nb else None
    q4 = lambda v: round(v, 4) if v is not None else None
    quotes = {"yes_bid": q4(ybid), "no_bid": q4(nbid), "yes_ask": q4(1 - nbid) if nbid else None, "no_ask": q4(1 - ybid) if ybid else None}
    ys, ns = sum(s or 0 for _, s in yb[:5]), sum(s or 0 for _, s in nb[:5])
    now = time.time()
    detail = f"top-5 YES bids {ys:,.0f} vs NO bids {ns:,.0f}"
    changed = False
    with L:
        cur = S["market"]
        if cur and cur["ticker"] == tk:
            changed = any(cur.get(k) != v for k, v in quotes.items())
            cur = dict(cur)
            cur.update(quotes)
            cur["quote_src"], cur["quote_t"] = "Kalshi orderbook (live, uncached)", now
            S["market"], S["market_t"] = cur, now
        S["book_t"] = now
        S["kparts"].update(book_imb=(ys - ns) / (ys + ns) if ys + ns > 0 else 0.0, book_detail=detail, book_t=now)
    src_set("kalshi_orderbook", True, f"{detail}; rtt {(now - t0) * 1000:.0f} ms")
    _flow_combine(now)
    if changed:
        MODEL_EV.set()


def trades_once():
    """Kalshi 2-minute taker imbalance (public trades; this endpoint costs 50 tokens, so every kalshi_trades_poll_s)."""
    with L:
        mk = S["market"]
    if not mk or time.time() >= mk["close"]:
        return
    try:
        tr = kget(f"/markets/trades?ticker={mk['ticker']}&limit=500", 6).get("trades") or []
    except Exception as e:
        src_set("kalshi_trades", False, repr(e))
        return
    now = time.time()
    yv = nv = 0.0
    for t in tr:
        ts = parse_ts(t.get("created_time"))
        if ts and now - ts <= 120:
            c = fnum(t.get("count_fp")) or 0
            if (t.get("taker_side") or t.get("taker_outcome_side")) == "yes":
                yv += c
            else:
                nv += c
    detail = f"2m taker YES {yv:,.0f} vs NO {nv:,.0f}"
    with L:
        vh = S.setdefault("vol2m_hist", deque(maxlen=1800))
        vh.append((now, yv + nv))
        S["kparts"].update(trade_imb=(yv - nv) / (yv + nv) if yv + nv > 0 else 0.0, trade_detail=detail, trade_t=now)
    src_set("kalshi_trades", True, detail)
    _flow_combine(now)


''')

# ---------------------------------------------------------------- volatility
rep('''def sigma(now, price):
    with L:
        mc = dict(S["minute_closes"])''', '''def _sigma_slow(now):
    """Pre-upgrade estimate: 1-minute-close realized vol blended with the Binance 5m-bar reference (used as the floor anchor)."""
    with L:
        mc = dict(S["minute_closes"])''')
rep('''    s1m = max(s1m, CFG["sigma_floor_bps_1m"] / 1e4, vref or 0.0)
    return s1m, s1m * price / math.sqrt(60)''', '''    return max(s1m, CFG["sigma_floor_bps_1m"] / 1e4, vref or 0.0)


def vol_fast(now):
    """EWMA volatility of the last vol_window_s (60) one-second log moves of the raw spot reference,
    half-life vol_halflife_s (recent seconds weigh more). Returns (sigma per 1 minute as a fraction, n returns)."""
    with L:
        rs = dict(S["raw_sec"])
    if not rs:
        return None, 0
    s1 = int(now) - 1
    if s1 - max(rs) > 5:
        return None, 0
    w_ = int(CFG["vol_window_s"])
    ps = _per_sec(rs, s1 - w_, s1)
    lam = 0.5 ** (1.0 / max(1.0, CFG["vol_halflife_s"]))
    num = den = 0.0
    n = 0
    for b in range(s1 - w_ + 1, s1 + 1):
        a = b - 1
        if a in ps and b in ps and ps[a] > 0:
            r = math.log(ps[b] / ps[a])
            wt = lam ** (s1 - b)
            num += wt * r * r
            den += wt
            n += 1
    if n < 20 or den <= 0:
        return None, n
    return math.sqrt(num / den * 60.0), n


def sigma(now, price):
    """Volatility used by core odds (A), crossover odds (B) and the cone. Recomputed once per second:
    60s EWMA of 1-second moves, floored at max(sigma_floor_bps_1m, vol_floor_frac x the slower 1m/5m estimate)."""
    sec = int(now)
    with L:
        c = S.get("sig_cache")
    if c and c[0] == sec:
        s1m = c[1]
    else:
        slow = _sigma_slow(now)
        fast, n = vol_fast(now)
        floor = max(CFG["sigma_floor_bps_1m"] / 1e4, CFG["vol_floor_frac"] * slow)
        s1m = max(fast, floor) if fast is not None else slow
        info = {"fast_bps_1m": r2(fast * 1e4) if fast is not None else None, "slow_bps_1m": r2(slow * 1e4),
                "floor_bps_1m": r2(floor * 1e4), "used_bps_1m": r2(s1m * 1e4), "n_returns": n,
                "floored": fast is not None and fast < floor,
                "method": (f"EWMA of last {CFG['vol_window_s']}s of 1s moves, half-life {CFG['vol_halflife_s']}s" if fast is not None
                           else "fallback: 1m closes / 5m bars (not enough 1s data)")}
        with L:
            S["sig_cache"] = (sec, s1m)
            S["vol"] = info
    return s1m, s1m * price / math.sqrt(60)''')

rep('''    h = hist_since(now - 1800)
    if len(h) >= 300:''', '''    with L:
        ac = S.get("act_cache")
    if ac and ac[0] == int(now):
        return ac[1], ac[2]
    h = hist_since(now - 1800)
    if len(h) >= 300:''')
rep('''    if not ratios:
        return 1.0, "activity unknown (no history yet) - treated as normal"
    r = sum(ratios) / len(ratios)
    return r, f"activity {r:.2f}x normal"''', '''    if not ratios:
        res = (1.0, "activity unknown (no history yet) - treated as normal")
    else:
        r = sum(ratios) / len(ratios)
        res = (r, f"activity {r:.2f}x normal")
    with L:
        S["act_cache"] = (int(now), res[0], res[1])
    return res''')

rep('''            ps = _per_second(rs["rh"], pre_secs[0], pre_secs[-1])''', '''            ps = _per_sec(rs["rs"], pre_secs[0], pre_secs[-1])''')

# ---------------------------------------------------------------- +1m / +2m
rep("    p5m, p10m = p_at(300), p_at(600)", "    p1m, p2m, p5m, p10m = p_at(60), p_at(120), p_at(300), p_at(600)")
rep('''    for lab, h, pv in (("+5m", 300, p5m), ("+10m", 600, p10m), ("SETTLE", T, p_yes)):''',
    '''    for lab, h, pv in (("+1m", 60, p1m), ("+2m", 120, p2m), ("+5m", 300, p5m), ("+10m", 600, p10m), ("SETTLE", T, p_yes)):''')
rep('''        "p_up": p_up, "p_yes": p_yes, "p_no": 100 - p_yes, "p_5m": p5m,''',
    '''        "p_up": p_up, "p_yes": p_yes, "p_no": 100 - p_yes, "p_1m": p1m, "p_2m": p2m, "p_5m": p5m,''')
rep('''        "data_source": src, "secs_left": int(T), "dist": d, "sigma_1m_bps": round(s1m * 1e4, 2),''',
    '''        "data_source": src, "secs_left": int(T), "dist": d, "sigma_1m_bps": round(s1m * 1e4, 2), "vol": dict(S.get("vol") or {}),''')

# ---------------------------------------------------------------- events / decide change tracking
rep('''      (ts, ticker, kind, side, price, p_yes, reason))
    fp = os.path.join(LOGDIR, "events.csv")''', '''      (ts, ticker, kind, side, price, p_yes, reason))
    EVT["v"] += 1
    fp = os.path.join(LOGDIR, "events.csv")''')
rep('''    sp = lambda s: p_yes if s == "YES" else 100 - p_yes

    def blocker(s):''', '''    sp = lambda s: p_yes if s == "YES" else 100 - p_yes
    prev_side = (W.get("call") or {}).get("side")
    prev_vkey = W.get("last_veto_key")
    exited = False

    def blocker(s):''')
rep('''            add_event(now, mk["ticker"], "EXIT", call["side"], M["brti"], p_yes, why)
            paper_exit(now, mk, why)''', '''            add_event(now, mk["ticker"], "EXIT", call["side"], M["brti"], p_yes, why)
            exited = True
            paper_exit(now, mk, why)''')
rep('''        add_event(now, mk["ticker"], "VETO", cand, M["brti"], p_yes, veto)
    W["last_veto_key"] = key''', '''        add_event(now, mk["ticker"], "VETO", cand, M["brti"], p_yes, veto)
    W["last_veto_key"] = key
    ch = []
    if exited:
        ch.append("EXIT")
    if (call["side"] if call else None) != prev_side:
        ch.append("call change")
    if key != prev_vkey:
        ch.append("veto change")
    M["_changes"] = ch''')

# ---------------------------------------------------------------- logging: 15s rows + change rows, CSV append
rep('''            "lock_pct", "lock_req_avg", "model_mode"]''', '''            "lock_pct", "lock_req_avg", "model_mode", "p_1m", "p_2m", "row_reason", "data_age_ms", "compute_ms"]''')
rep('''def write_day_csv(day):
    rows = q(''', '''CSVL = threading.RLock()
CSV_READY = set()


def write_day_csv(day):
    with CSVL:
        _write_day_csv(day)


def append_day_csv(row):
    """Append one row; the first row of each day per engine run rewrites the day file once (header may have new columns)."""
    day = row["time_phx"][:10]
    fp = os.path.join(LOGDIR, f"minute_log_{day}.csv")
    with CSVL:
        if day not in CSV_READY or not os.path.exists(fp):
            _write_day_csv(day)
            CSV_READY.add(day)
            return
        with open(fp, "a", newline="") as f:
            csv.writer(f).writerow([row.get(c) for c in MIN_COLS])


def _write_day_csv(day):
    rows = q(''')
rep('''    lm = q("SELECT MAX(ts) m FROM minute_log WHERE ticker=?", (tk,))
    W.update({"ticker": tk, "call": call, "last_veto_key": None, "minute": int(lm[0]["m"] // 60) if lm and lm[0]["m"] else None, "trade": open_trade(tk), "last_p_yes": 50})''',
    '''    lm = q("SELECT MAX(ts) m FROM minute_log WHERE ticker=?", (tk,))
    rib = [[r["ts"], r["p_yes"]] for r in q("SELECT ts,p_yes FROM ticks WHERE ticker=? ORDER BY ts", (tk,))]
    W.update({"ticker": tk, "call": call, "last_veto_key": None, "bucket": int(lm[0]["m"] // CFG["log_every_s"]) if lm and lm[0]["m"] else None,
              "trade": open_trade(tk), "last_p_yes": 50, "ribbon": rib})''')

rep_block("def log_minute(M, mk, now):", "def settle_window(w, result, price, source):", '''def log_row(M, mk, now):
    """One row every log_every_s (15s) plus an extra row the moment the call, an EXIT or the veto changes."""
    b = int(now // CFG["log_every_s"])
    why = []
    if W.get("bucket") != b:
        why.append(f"{CFG['log_every_s']:g}s")
    why += M.get("_changes") or []
    if not why:
        return
    W["bucket"] = b
    i = M["inputs"]
    lat = M.get("lat") or {}
    row = {
        "ts": now, "time_phx": phx_str(now), "ticker": mk["ticker"], "strike": mk["strike"], "brti": r2(M["brti"]),
        "secs_left": M["secs_left"], "in_a_core": r2(i["A"]), "in_b_cross": r2(i["B"]), "in_c_flow": r2(i["C"]),
        "in_d_momentum": r2(i["D"]), "in_e_regime": r2(i["E"]), "in_f_reversal": r2(i["F"]),
        "reversal_warning": 1 if M["reversal"] else 0, "p_yes": round(M["p_yes"]), "p_no": 100 - round(M["p_yes"]),
        "p_5m": round(M["p_5m"]), "p_10m": round(M["p_10m"]), "p_cross": round(M["p_cross"] * 100),
        "range_lo": r2(M["range"]["lo"]), "range_mid": r2(M["range"]["mid"]), "range_hi": r2(M["range"]["hi"]),
        "confidence": M["confidence"], "conf_reason": M["conf_reason"], "call": M["call"],
        "yes_bid": mk.get("yes_bid"), "yes_ask": mk.get("yes_ask"), "no_bid": mk.get("no_bid"), "no_ask": mk.get("no_ask"),
        "edge_yes": r2(M["edge_yes"], 1), "edge_no": r2(M["edge_no"], 1), "veto": M.get("veto") or "",
        "flow_side": M["flow"]["side"], "flow_strength": M["flow"]["strength"], "data_source": M["data_source"],
        "result": None, "settle_price": None,
        "req_edge_yes": r2(M.get("req_yes"), 2), "req_edge_no": r2(M.get("req_no"), 2),
        "fee_yes_c": r2(kfee(mk.get("yes_ask")) * 100, 2) if mk.get("yes_ask") else None,
        "fee_no_c": r2(kfee(mk.get("no_ask")) * 100, 2) if mk.get("no_ask") else None,
        "p_lock": r2(M["lock"]["p_lock_yes"], 2), "lock_pct": r2(M["lock"]["locked_pct"], 1),
        "lock_req_avg": r2(M["lock"]["req_avg"]), "model_mode": M["model_mode"],
        "p_1m": round(M["p_1m"]), "p_2m": round(M["p_2m"]), "row_reason": ",".join(why),
        "data_age_ms": r2(lat.get("data_age_ms"), 1), "compute_ms": r2(lat.get("compute_ms"), 2),
    }
    x(f"INSERT INTO minute_log({','.join(MIN_COLS)}) VALUES({','.join('?' * len(MIN_COLS))})", [row[c] for c in MIN_COLS])
    x("UPDATE windows SET last_p_yes=?, last_call=? WHERE ticker=?", (M["p_yes"], M["call"], mk["ticker"]))
    append_day_csv(row)
    if len(why) > 1 or why[0] != f"{CFG['log_every_s']:g}s" or b % 4 == 0:
        log(f"ROW[{row['row_reason']}] {mk['ticker']} brti={M['brti']:.2f} K={mk['strike']} left={M['secs_left']}s P(YES)={M['p_yes']:.0f} "
            f"cross={M['p_cross'] * 100:.0f}% {M['call']} {M['confidence']} veto={M.get('veto')} lat={lat.get('total_ms')}ms")


def publish_now(t_start, M):
    """Build the dashboard payload ONCE per compute and hand it to every SSE client (latest-only)."""
    t_c = time.time()
    with L:
        raw_t, brti_t, rsrc = S["raw_t"], S["brti_t"], S["raw_src"]
    src_t = max(raw_t or 0, brti_t or 0)
    try:
        d = api_dash()
    except Exception as ex:
        log(f"publish error {ex!r}")
        return
    t_b = time.time()
    lat = {"pub_ts": t_b, "src_ts": src_t, "src": rsrc if (raw_t or 0) >= (brti_t or 0) else "BRTI 1s point",
           "data_age_ms": round(max(0.0, t_b - src_t) * 1000, 1) if src_t else None,
           "spot_age_ms": round(max(0.0, t_b - raw_t) * 1000, 1) if raw_t else None,
           "brti_age_ms": round(max(0.0, t_b - brti_t) * 1000, 1) if brti_t else None,
           "model_ms": round((t_c - t_start) * 1000, 2), "compute_ms": round((t_b - t_start) * 1000, 2)}
    lat["total_ms"] = round((lat["data_age_ms"] or 0) + lat["compute_ms"], 1)
    lat["red"] = lat["total_ms"] > CFG["lat_red_ms"]
    d["lat"] = lat
    if M is not None:
        M["lat"] = lat
    b = json.dumps(d, default=str, separators=(",", ":")).encode()
    ser = (time.time() - t_b) * 1000
    with PUBC:
        PUB["ver"] += 1
        PUB["data"] = b
        PUBC.notify_all()
    LAT.append((t_b, lat["data_age_ms"], lat["compute_ms"], round(ser, 2), lat["brti_age_ms"], lat["spot_age_ms"], lat["total_ms"]))


def model_cycle(trigger="1s"):
    t_start = time.time()
    now = t_start
    with L:
        mk = dict(S["market"]) if S["market"] else None
        S["beat"]["model"] = now
        have_price = S["brti"] is not None
    if mk and now >= mk["close"]:
        mk = None
    if not mk or not mk.get("strike") or not have_price:
        with L:
            S["model"] = {"status": "NO MARKET" if not mk else "WAITING", "ts": now,
                          "note": S["market_note"] if not mk else "waiting for BRTI/strike"}
        if not mk and W.get("ticker"):
            W.clear(); W["ticker"] = None
        publish_now(t_start, None)
        return
    if W.get("ticker") != mk["ticker"]:
        start_window(mk)
    M = compute(now, mk)
    W["last_p_yes"] = M["p_yes"]
    M["req_yes"] = required_edge(mk.get("yes_ask"), mk.get("yes_bid"))
    M["req_no"] = required_edge(mk.get("no_ask"), mk.get("no_bid"))
    M["trigger"] = trigger
    decide(M, mk, now)
    sec = int(now)
    new_sec = W.get("tick_sec") != sec
    if new_sec:
        W["tick_sec"] = sec
        W.setdefault("ribbon", []).append([round(now, 2), M["p_yes"]])
    with L:
        S["model"] = M
    publish_now(t_start, M)
    if new_sec:  # one tick row per second (after publishing, so DB time never delays the screen)
        i = M["inputs"]
        x("INSERT INTO ticks(ts,ticker,p_yes,p_cross,brti,secs_left,yes_above,yes_bid,yes_ask,no_bid,no_ask,in_a,in_b,in_c,in_d,in_e,in_f,"
          "p_up,p_lock,model_mode) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
          (now, mk["ticker"], M["p_yes"], M["p_cross"], M["brti"], M["secs_left"], 1 if mk["yes_above"] else 0,
           mk.get("yes_bid"), mk.get("yes_ask"), mk.get("no_bid"), mk.get("no_ask"),
           i["A"], i["B"], i["C"], i["D"], i["E"], i["F"], M["p_up"], M["lock"]["p_lock_yes"], "late" if M["late"] else "full"))
    log_row(M, mk, now)


def model_runner():
    """Recompute at least every model_interval_s (1s, aligned to the second) and immediately on any new price/quote,
    coalescing bursts to at most one compute per model_min_gap_s."""
    last = 0.0
    while True:
        now = time.time()
        nxt = math.floor(now / CFG["model_interval_s"]) * CFG["model_interval_s"] + CFG["model_interval_s"] + 0.01
        trig = MODEL_EV.wait(timeout=max(0.0, nxt - now))
        gap = CFG["model_min_gap_s"] - (time.time() - last)
        if trig and gap > 0:
            time.sleep(gap)
        MODEL_EV.clear()
        last = time.time()
        try:
            model_cycle("price" if trig else "1s")
        except Exception as e:
            log(f"[model] error: {e!r}")
            traceback.print_exc()
        with L:
            S["beat"]["model"] = time.time()


def _pct(vals, p):
    v = sorted(z for z in vals if z is not None)
    if not v:
        return None
    k = (len(v) - 1) * p
    f = int(k)
    c = min(f + 1, len(v) - 1)
    return round(v[f] + (v[c] - v[f]) * (k - f), 1)


def lat_summary(window_s=300):
    now = time.time()
    rows = [r for r in list(LAT) if now - r[0] <= window_s]
    out = {"window_s": window_s, "n_computes": len(rows), "computes_per_s": round(len(rows) / window_s, 2)}
    for j, c in enumerate(["data_age_ms", "compute_ms", "serialize_ms", "brti_age_ms", "spot_age_ms", "total_ms"]):
        vals = [r[j + 1] for r in rows]
        out[c] = {"median": _pct(vals, 0.5), "p95": _pct(vals, 0.95)}
    cl = [r for r in list(CLAT) if now - r[0] <= window_s]
    out["browser"] = {"n": len(cl)}
    for j, c in enumerate(["wire_ms", "render_ms", "e2e_ms"]):
        out["browser"][c] = {"median": _pct([r[j + 1] for r in cl], 0.5), "p95": _pct([r[j + 1] for r in cl], 0.95)}
    with PUBC:
        out["sse_clients"] = S.get("sse_clients", 0)
    return out


def latlog_once():
    s = lat_summary(60)
    b = s["browser"]
    log(f"LAT 60s: n={s['n_computes']} data_age med {s['data_age_ms']['median']} p95 {s['data_age_ms']['p95']} | compute med "
        f"{s['compute_ms']['median']} p95 {s['compute_ms']['p95']} | total med {s['total_ms']['median']} p95 {s['total_ms']['p95']} | "
        f"brti_age med {s['brti_age_ms']['median']} | browser e2e med {b['e2e_ms']['median']} p95 {b['e2e_ms']['p95']} (n={b['n']}) | "
        f"kalshi {kalshi_rate_summary()['req_per_s_60s']} req/s, 429s={KR['n429']} | sse={s['sse_clients']}")


''')

# ---------------------------------------------------------------- API: caching, new fields
rep('''def pnl_stats(now):
    rows = q(''', '''def pnl_stats(now):
    return cached("pnl", 5, lambda: _pnl_stats(now))


def _pnl_stats(now):
    rows = q(''')
rep('''        "p_5m": round(M["p_5m"]) if live else None, "p_10m": round(M["p_10m"]) if live else None,''',
    '''        "p_1m": round(M["p_1m"]) if live else None, "p_2m": round(M["p_2m"]) if live else None,
        "p_5m": round(M["p_5m"]) if live else None, "p_10m": round(M["p_10m"]) if live else None,''')
rep('''    out["reweight_proposal_ready"] = bool(sc.get("reweight_proposal_ready"))
    return out''', '''    out["reweight_proposal_ready"] = bool(sc.get("reweight_proposal_ready"))
    out["latency"] = M.get("lat")
    out["volatility"] = M.get("vol") if live else None
    out["quote_source"] = mk.get("quote_src") if mk else None
    out["quote_age_s"] = round(now - mk["quote_t"], 1) if mk and mk.get("quote_t") else None
    out["screener_read"] = screener_summary()
    out["kalshi_rate"] = kalshi_rate_summary()
    with L:
        out["spot_ref"] = {"src": S["raw_src"], "age_s": round(now - S["raw_t"], 2) if S["raw_t"] else None, "ws_msgs": S.get("ws_n", 0)}
    return out''')
rep('''def chart_series(t0):
    with L:
        h = [p for p in S["hist"] if p[0] >= t0]
        off = set(S.get("official_secs", set()))
    out = []
    for t, p in h:
        if off and int(t) not in off:
            continue
        if out and t <= out[-1][0]:
            continue
        out.append((t, p))
    return out''', '''def chart_series(t0):
    out = []
    with L:
        off = S.get("official_secs")
        for t, p in reversed(S["hist"]):
            if t < t0:
                break
            if off and int(t) not in off:
                continue
            out.append((t, p))
    out.reverse()
    return out''')
rep('''    wins = q("SELECT ticker,close_ts,result,settle_price,last_call,last_p_yes FROM windows WHERE result IN ('YES','NO') ORDER BY close_ts DESC LIMIT 5")
    for w in wins:
        t = open_trade(w["ticker"])
        w["trade_pnl"] = r2(t["pnl"]) if t else None
        w["trade_side"] = t["side"] if t else None
        w["close_phx"] = phx(w["close_ts"]).strftime("%I:%M %p")
    d["last5"] = wins''', '''    def _last5():
        wins = q("SELECT ticker,close_ts,result,settle_price,last_call,last_p_yes FROM windows WHERE result IN ('YES','NO') ORDER BY close_ts DESC LIMIT 5")
        for w in wins:
            t = open_trade(w["ticker"])
            w["trade_pnl"] = r2(t["pnl"]) if t else None
            w["trade_side"] = t["side"] if t else None
            w["close_phx"] = phx(w["close_ts"]).strftime("%I:%M %p")
        return wins
    d["last5"] = cached("last5", 15, _last5)''')
rep('''        d["model"] = {k: M.get(k) for k in ("p_yes", "p_cross", "p_5m", "p_10m", "range", "cone", "points", "inputs",''',
    '''        d["model"] = {k: M.get(k) for k in ("p_yes", "p_cross", "p_1m", "p_2m", "p_5m", "p_10m", "range", "cone", "points", "inputs", "vol",''')
rep('''        d["events"] = q("SELECT ts,kind,side,price,p_yes,reason FROM events WHERE ticker=? ORDER BY ts", (mk["ticker"],))
        d["ribbon"] = [[r["ts"], r["p_yes"]] for r in q("SELECT ts,p_yes FROM ticks WHERE ticker=? ORDER BY ts", (mk["ticker"],))]''',
    '''        tk = mk["ticker"]
        d["events"] = cached("ev:" + tk, 30, lambda: q("SELECT ts,kind,side,price,p_yes,reason FROM events WHERE ticker=? ORDER BY ts", (tk,)))
        rib = list(W.get("ribbon") or []) if W.get("ticker") == tk else []
        if not rib:
            rib = cached("rib:" + tk, 5, lambda: [[r["ts"], r["p_yes"]] for r in q("SELECT ts,p_yes FROM ticks WHERE ticker=? ORDER BY ts", (tk,))])
        st_ = max(1, len(rib) // 450)
        d["ribbon"] = rib[::st_] + ([rib[-1]] if rib and (len(rib) - 1) % st_ else [])''')

# ---------------------------------------------------------------- HTTP: SSE stream, latency endpoints
rep('''            elif path == "/api/health":''', '''            elif path == "/api/stream":
                self._stream()
            elif path == "/api/latency":
                qs = dict(p.split("=", 1) for p in (self.path.split("?", 1)[1].split("&") if "?" in self.path else []) if "=" in p)
                win = int(fnum(qs.get("s")) or 300)
                self._send(200, json.dumps({"server_ts": time.time(), **lat_summary(win), "screener_read": screener_summary(),
                                            "kalshi_rate": kalshi_rate_summary()}, indent=1), "application/json")
            elif path == "/api/clientlat":
                from urllib.parse import parse_qs
                qs = parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
                arr = lambda k: [fnum(v) for v in (qs.get(k, [""])[0].split(",")) if fnum(v) is not None]
                w_, r_, e_ = arr("wire"), arr("render"), arr("e2e")
                now = time.time()
                for j in range(min(len(w_), len(r_), len(e_))):
                    CLAT.append((now, w_[j], r_[j], e_[j]))
                self._send(200, json.dumps({"ok": True, "n": min(len(w_), len(r_), len(e_))}), "application/json")
            elif path == "/api/health":''')
rep('''                self._send(200, json.dumps({"ok": True, "uptime_s": round(time.time() - S["started"]),
                                            "beats_age_s": {k: round(time.time() - v, 1) for k, v in beat.items()}}), "application/json")''',
    '''                self._send(200, json.dumps({"ok": True, "uptime_s": round(time.time() - S["started"]),
                                            "beats_age_s": {k: round(time.time() - v, 1) for k, v in beat.items()},
                                            "latency_60s": lat_summary(60)}), "application/json")''')
rep('''    def do_GET(self):
        path = self.path.split("?")[0]''', '''    def _stream(self):
        """Server-Sent Events: push every new forecast payload (latest-only; slow clients skip stale frames)."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        with PUBC:
            S["sse_clients"] = S.get("sse_clients", 0) + 1
        seen = -1
        try:
            self.wfile.write(b"retry: 1000\\n\\n")
            self.wfile.flush()
            while True:
                with PUBC:
                    if PUB["ver"] == seen:
                        PUBC.wait(timeout=10)
                    ver, data = PUB["ver"], PUB["data"]
                if ver == seen or not data:
                    self.wfile.write(b": ping\\n\\n")
                else:
                    seen = ver
                    self.wfile.write(b"data: " + data + b"\\n\\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with PUBC:
                S["sse_clients"] = max(0, S.get("sse_clients", 1) - 1)

    def do_GET(self):
        path = self.path.split("?")[0]''')

# ---------------------------------------------------------------- main
rep('''    for fn in (composite_once, market_once, price_once):
        try:
            fn()
        except Exception as e:
            log(f"init {fn.__name__}: {e!r}")
    loop("price", price_once, CFG["price_poll_s"])
    loop("market", market_once, CFG["market_poll_s"])
    loop("composite", composite_once, CFG["composite_poll_s"])
    loop("regime", regime_once, CFG["regime_poll_s"])
    loop("settle", settle_once, CFG["settle_poll_s"])
    loop("model", model_cycle, CFG["model_interval_s"], align=True)
    loop("raw", raw_sample_once, 1.0)
    loop("fees", fee_refresh, CFG["fee_refresh_s"])''', '''    for fn in (composite_once, markets_once, book_once, price_once):
        try:
            fn()
        except Exception as e:
            log(f"init {fn.__name__}: {e!r}")
    threading.Thread(target=screener_watch, name="screener_watch", daemon=True).start()
    if CFG["coinbase_ws"]:
        threading.Thread(target=coinbase_ws, name="coinbase_ws", daemon=True).start()
    loop("price", price_once, 0.5)
    loop("kmarkets", markets_once, 1.0)
    loop("kbook", book_once, CFG["kalshi_book_poll_s"])
    loop("ktrades", trades_once, CFG["kalshi_trades_poll_s"])
    loop("composite", composite_once, CFG["composite_poll_s"])
    loop("regime", regime_once, CFG["regime_poll_s"])
    loop("settle", settle_once, CFG["settle_poll_s"])
    loop("raw", raw_sample_once, 1.0)
    loop("fees", fee_refresh, CFG["fee_refresh_s"])
    loop("latlog", latlog_once, 60)
    threading.Thread(target=model_runner, name="model", daemon=True).start()''')
rep('''(/workspace/btc15-screener-data/*.json files and GET http://127.0.0.1:8765).''',
    '''(/workspace/btc15-screener-data/*.json files, watched with inotify; no HTTP to the screener).''')
# the old HTTP fallback to the screener in market_once is gone with market_once; make sure nothing else polls it
assert "screener_url\"] + \"/api" not in src, "screener HTTP poll still present"
open(P, "w").write(src)
print("patched OK", len(src.splitlines()), "lines")
