#!/usr/bin/env python3
"""
BOSS - master KXBTC15M (Kalshi BTC 15-minute) prediction engine + dashboard server.

PAPER ONLY. This program never places orders, never uses Kalshi API keys, and never
creates/touches any .STOP or .DISABLE file. It only READS other bots' data
(/workspace/btc15-screener-data/*.json files, watched with inotify; no HTTP to the screener).
Dashboard + JSON API: http://127.0.0.1:8770/
"""
import email.utils
import concurrent.futures as cf
import csv, json, math, os, re, sqlite3, sys, threading, time, traceback, urllib.request, urllib.error
import asyncio, ctypes, gzip, http.client, select, struct
from collections import deque
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from zoneinfo import ZoneInfo
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import crosswarn as CWN  # strike-cross warning (shared with research/crosswarn/*.py)
import confirm as CFM  # confirmed-move SHADOW model (shared with research/confirm/backtest.py)
import demo_kalshi as DK  # Kalshi DEMO exchange mirror (fake money)
import stallguard as SGM  # stall dumper + soft watchdog (Dec 15 2026)

BASE = os.path.dirname(os.path.abspath(__file__))
LOGDIR = os.path.join(BASE, "logs")
DATADIR = os.path.join(BASE, "data")
WEBDIR = os.path.join(BASE, "web")
os.makedirs(LOGDIR, exist_ok=True)
os.makedirs(DATADIR, exist_ok=True)
PHX = ZoneInfo("America/Phoenix")
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
UA = {"User-Agent": "BOSS-paper-model/1.0 (read-only, no keys)", "Accept": "application/json"}

DEFAULT_CFG = {
    "host": "127.0.0.1", "port": 8770, "series": "KXBTC15M",
    "model_interval_s": 1, "price_poll_s": 1.0, "market_poll_s": 5, "composite_poll_s": 10,
    "regime_poll_s": 60, "settle_poll_s": 10,
    "min_edge_pts": 5.0, "call_min_prob": 60, "cross_lock": 0.45,
    "exit_side_below": 52, "exit_cross": 0.60, "exit_fade_pts": 10,
    "momentum_cap_pts": 10, "regime_cap_pts": 5, "flow_max_pts": 6, "reversal_max_pts": 6,
    "momentum_persistence": 0.25, "cross_damp": 0.15, "sigma_floor_bps_1m": 1.5,
    "rev_sigma": 1.0, "rev_frac": 0.35, "rev_min_usd": 8.0,
    "stale_after_s": 10, "screener_max_age_s": 2, "include_fees": True, "contracts": 1,
    "fallback_settle_after_s": 600,
    "fee_refresh_s": 1800, "fee_pdf_refresh_s": 21600, "edge_buffer_cents": 1.0,
    "late_window_s": 180, "late_residual_frac": 0.25, "late_residual_max_pts": 3.0,
    "raw_est_err_usd": 1.0, "reweight_min_windows": 300, "reweight_refresh_every": 50,
    "screener_state_file": "/workspace/btc15-screener-data/state.json",
    "screener_flow_file": "/workspace/btc15-screener-data/flow.json",
    "screener_chart_file": "/workspace/btc15-screener-data/chart.json",
    "screener_url": "http://127.0.0.1:8765",
    # speed upgrade (Dec 13, 2026)
    "model_min_gap_s": 0.25, "log_every_s": 15, "kalshi_max_rps": 6.0, "kalshi_book_poll_s": 1.0,
    "kalshi_trades_poll_s": 2.0, "kalshi_live_poll_s": 1.0, "kalshi_markets_poll_s": 5.0,
    "vol_window_s": 60, "vol_halflife_s": 15, "vol_floor_frac": 0.5, "coinbase_ws": True, "lat_red_ms": 1000,
    "veto_debounce_s": 3.0,
    # smart exit + add-on (Dec 14, 2026; backtest in research/multientry). Both switchable.
    # multi-trade (Dec 14, 2026, Zach: "THERE SHOULDNT BE A ONE TRADE PER WINDOW RULE"): after an exit BOSS may enter again in the same
    # window on either side (reentry), never in the same model tick as the exit and not within reentry_cooldown_s of it. One open side at a time.
    # Kalshi DEMO mirror (Dec 14, 2026): mirrors paper ENTRY/ADD/PAPER_EXIT as demo IOC orders. Credentials are read at startup
    # from demo_env_file (key id + PEM path), never stored in BOSS files.
    **DK.DEFAULTS,
    "reentry": True, "reentry_cooldown_s": 5,
    # fix830 (Dec 15, 2026): after an exit, a new entry on the OPPOSITE side waits this many seconds (flip buys included).
    # Quick replay research/cooldown/cooldown_replay.py: 10s best on all history (+12.99) and Dec 15 (+8.39). 0 = off.
    "opposite_reentry_cooldown_s": 10,
    # flip + EV entries (Dec 14, 2026 3:23 PM, Zach). FLIP: holding a side, raw spot already through the strike against it and cross
    # warning >= flip_cw_level against it -> exit now (overrides SMART HOLD) and buy the other side in the same step if EV > 0.
    # EV entries: the cross-risk lock / reversal warning block only buys AGAINST the projected settlement side (P(YES) > 50 -> YES).
    "flip_enabled": True, "flip_max_per_direction": 1, "flip_cw_level": 2, "flip_min_secs": 20,
    "ev_entry": True,
    "smart_exit": False, "smart_ps_below": 35, "smart_cw_level": 2,
    # floor65 (Dec 16, 2026, Zach: "65 on buys and keep exits where they are"): no new BUY (paper entry, flip buy, add-on,
    # demo/live mirror buy, buy retry, catch-up buy) at a price below this for the side being bought. 0 = off. SELLS/EXITS are never affected.
    "min_entry_price": 0.65,
    "addon": False, "addon_cap": 3, "addon_gap_s": 60, "addon_ps": 70, "addon_edge_extra": 3.0, "addon_pc_max": 0.30, "addon_min_secs": 60,
    # confirmed-move SHADOW model (Dec 13, 2026). "current" = A-F drive P(YES) exactly as before; the confirmed model is
    # computed, shown, logged and scored in shadow. "confirmed" = the confirmed model drives P(YES)/calls/paper trades.
    "model_version": "current", "venue_ws": True, "venue_keep_s": 1500,
    **CFM.DEFAULTS,
    **CWN.DEFAULTS,
}


def load_cfg():
    p = os.path.join(BASE, "config.json")
    cfg = dict(DEFAULT_CFG)
    if os.path.exists(p):
        with open(p) as f:
            cfg.update(json.load(f))
    else:
        with open(p, "w") as f:
            json.dump(DEFAULT_CFG, f, indent=2)
    return cfg


CFG = load_cfg()


def log(*a):
    print(datetime.now(PHX).strftime("%Y-%m-%d %H:%M:%S MST"), *a, flush=True)


def get_json(url, timeout=6):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


KHOST = "api.elections.kalshi.com"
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


def read_json_file(p):
    with open(p, "rb") as f:
        return json.loads(f.read())


def fnum(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def parse_ts(v):
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return v / 1000.0 if v > 1e11 else float(v)
    s = str(v).strip()
    try:
        f = float(s)
        return f / 1000.0 if f > 1e11 else f
    except ValueError:
        pass
    s = re.sub(r"(\.\d{6})\d+", r"\1", s.replace("Z", "+00:00"))
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def ninv(p):
    p = min(max(p, 1e-9), 1 - 1e-9)
    lo, hi = -12.0, 12.0
    for _ in range(80):
        mid = (lo + hi) / 2
        if ncdf(mid) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


FEE_FILE = os.path.join(DATADIR, "fee_schedule.json")
FEE = {  # last-known values; refreshed live by fee_refresh(). Verified 2026-12-13 from the sources below.
    "fee_type": "quadratic", "multiplier": 1.0, "coef": 0.07, "maker_coef": 0.0175,
    "formula": "fee = round up(M x 0.07 x C x P x (1-P)), rounded up to a centicent ($0.0001)",
    "series_source": "https://api.elections.kalshi.com/trade-api/v2/series/KXBTC15M (fee_type, fee_multiplier)",
    "coef_source": "https://kalshi.com/docs/kalshi-fee-schedule.pdf (General Trading Fees)",
    "series_fetched_at": None, "coef_fetched_at": None, "cached": True,
    "detail": "built-in last-known values (verified 2026-12-13); not yet refreshed live",
    "scheduled_changes": [],
}
try:
    with open(FEE_FILE) as _f:
        FEE.update(json.load(_f))
        FEE["cached"] = True
except Exception:
    pass


def kfee(p):
    """Kalshi taker fee for 1 contract (dollars): ceil_to_centicent(M * coef * P * (1-P))."""
    if not CFG["include_fees"] or not p or p <= 0 or p >= 1:
        return 0.0
    raw = float(FEE.get("multiplier") or 1.0) * float(FEE.get("coef") or 0.07) * p * (1 - p)
    return math.ceil(round(raw * 10000, 6)) / 10000.0


def required_edge(ask, bid):
    """Minimum edge (points) to paper-buy at 'ask': fee + half the bid/ask spread + buffer, all in cents."""
    if not ask or ask <= 0 or ask >= 1:
        return None
    if bid is None or bid <= 0:
        return None
    return kfee(ask) * 100 + max(0.0, (ask - bid) * 100 / 2) + CFG["edge_buffer_cents"]


def phx(ts):
    return datetime.fromtimestamp(ts, PHX)


def phx_str(ts):
    return phx(ts).strftime("%Y-%m-%d %H:%M:%S")


def r2(x, n=2):
    return None if x is None else round(x, n)

# ----------------------------------------------------------------------------- DB
DB = sqlite3.connect(os.path.join(DATADIR, "boss.sqlite"), check_same_thread=False, isolation_level=None)
DB.row_factory = sqlite3.Row
DB.execute("PRAGMA journal_mode=WAL")
DBL = threading.RLock()
MIN_COLS = ["ts", "time_phx", "ticker", "strike", "brti", "secs_left", "in_a_core", "in_b_cross", "in_c_flow",
            "in_d_momentum", "in_e_regime", "in_f_reversal", "reversal_warning", "p_yes", "p_no", "p_5m", "p_10m",
            "p_cross", "range_lo", "range_mid", "range_hi", "confidence", "conf_reason", "call", "yes_bid", "yes_ask",
            "no_bid", "no_ask", "edge_yes", "edge_no", "veto", "flow_side", "flow_strength", "data_source",
            "result", "settle_price", "req_edge_yes", "req_edge_no", "fee_yes_c", "fee_no_c", "p_lock",
            "lock_pct", "lock_req_avg", "model_mode", "p_1m", "p_2m", "row_reason", "data_age_ms", "compute_ms",
            "d_confirmed", "cf_agree", "cf_avail", "cf_dir", "cf_move_usd", "vol_factor", "cf_label", "warnings", "p_shadow",
            "shadow_call", "shadow_conf", "model_version",
            "cw_level", "cw_p30", "cw_p60", "cw_eta", "cw_dir", "cw_spot_k", "cw_avg_k", "cw_exit_shadow"]
with DBL:
    DB.executescript(
        "CREATE TABLE IF NOT EXISTS minute_log(id INTEGER PRIMARY KEY, " + ", ".join(c + " " for c in MIN_COLS) + ");"
        "CREATE INDEX IF NOT EXISTS ml_tk ON minute_log(ticker);"
        "CREATE TABLE IF NOT EXISTS ticks(ts REAL, ticker TEXT, p_yes REAL, p_cross REAL, brti REAL);"
        "CREATE INDEX IF NOT EXISTS ticks_tk ON ticks(ticker);"
        "CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL, ticker TEXT, kind TEXT, side TEXT, price REAL, p_yes REAL, reason TEXT);"
        "CREATE INDEX IF NOT EXISTS ev_tk ON events(ticker);"
        "CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY, ticker TEXT, side TEXT, qty INTEGER, entry_ts REAL, entry_price REAL, entry_fee REAL, p_entry REAL, edge REAL, exit_ts REAL, exit_price REAL, exit_fee REAL, exit_reason TEXT, result TEXT, settle_price REAL, pnl REAL, closed_ts REAL, status TEXT);"
        "CREATE TABLE IF NOT EXISTS windows(ticker TEXT PRIMARY KEY, event_ticker TEXT, strike REAL, yes_above INTEGER, open_ts REAL, close_ts REAL, result TEXT, settle_price REAL, settle_source TEXT, settled_ts REAL, last_p_yes REAL, last_call TEXT);"
    )


TICK_EXTRA = ["secs_left", "yes_above", "yes_bid", "yes_ask", "no_bid", "no_ask", "in_a", "in_b", "in_c", "in_d",
              "in_e", "in_f", "p_up", "p_lock", "model_mode", "p_shadow", "d_shadow", "cf_agree", "cf_avail", "vol_factor"]


def _migrate():
    with DBL:
        # multi-trade (Dec 14, 2026): drop UNIQUE(ticker) on trades so one window can hold several paper trades (one row per trade).
        row = DB.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='trades'").fetchone()
        if row and "UNIQUE" in (row[0] or "").upper():
            cols = ", ".join(r[1] for r in DB.execute("PRAGMA table_info(trades)").fetchall())
            DB.execute("BEGIN")
            DB.execute("ALTER TABLE trades RENAME TO trades_uniq_old")
            DB.execute("CREATE TABLE trades(id INTEGER PRIMARY KEY, ticker TEXT, side TEXT, qty INTEGER, entry_ts REAL, entry_price REAL, entry_fee REAL, p_entry REAL, edge REAL, exit_ts REAL, exit_price REAL, exit_fee REAL, exit_reason TEXT, result TEXT, settle_price REAL, pnl REAL, closed_ts REAL, status TEXT)")
            DB.execute(f"INSERT INTO trades({cols}) SELECT {cols} FROM trades_uniq_old")
            DB.execute("DROP TABLE trades_uniq_old")
            DB.execute("COMMIT")
            print("migrated trades: removed UNIQUE(ticker) for multiple trades per window", flush=True)
        DB.execute("CREATE INDEX IF NOT EXISTS trades_tk ON trades(ticker)")
        have = {r[1] for r in DB.execute("PRAGMA table_info(minute_log)").fetchall()}
        for c in MIN_COLS:
            if c not in have:
                DB.execute(f"ALTER TABLE minute_log ADD COLUMN {c}")
        have = {r[1] for r in DB.execute("PRAGMA table_info(ticks)").fetchall()}
        for c in TICK_EXTRA:
            if c not in have:
                DB.execute(f"ALTER TABLE ticks ADD COLUMN {c}")
        DB.executescript(
            "CREATE TABLE IF NOT EXISTS scores(ticker TEXT PRIMARY KEY, close_ts REAL, result TEXT, src TEXT, n INTEGER, n_mkt INTEGER,"
            " brier_model REAL, brier_model_m REAL, brier_market REAL, loo TEXT, scored_ts REAL);"
            "CREATE TABLE IF NOT EXISTS score_points(ticker TEXT, ts REAL, secs_left REAL, p_model REAL, p_market REAL, outcome INTEGER,"
            " yes_above INTEGER, in_a REAL, in_b REAL, in_c REAL, in_d REAL, in_e REAL, in_f REAL);"
            "CREATE INDEX IF NOT EXISTS sp_tk ON score_points(ticker);")
        for tbl, cols in (("scores", ["brier_shadow", "n_shadow", "brier_model_s", "brier_market_s"]), ("score_points", ["p_shadow"]),
                          ("trades", ["nitro"])):
            have = {r[1] for r in DB.execute(f"PRAGMA table_info({tbl})").fetchall()}
            for c in cols:
                if c not in have:
                    DB.execute(f"ALTER TABLE {tbl} ADD COLUMN {c}")


_migrate()


def q(sql, args=()):
    with DBL:
        return [dict(r) for r in DB.execute(sql, args).fetchall()]


def x(sql, args=()):
    with DBL:
        cur = DB.execute(sql, args)
        return cur.lastrowid

# ----------------------------------------------------------------------------- shared state
L = threading.RLock()
S = {
    "brti": None, "brti_t": 0.0, "brti_src": "none", "hist": deque(maxlen=9000), "minute_closes": {},
    "market": None, "market_t": 0.0, "market_note": "starting", "next_market": None,
    "flow": {"edge": 0.0, "side": "BALANCED", "strength": 0, "detail": "warming up", "parts": {}},
    "regime": {"score": 0.0, "detail": "warming up", "parts": {}},
    "composite": None, "composite_t": 0.0, "exch": {}, "coinbase": None,
    "sources": {}, "model": None, "ld_t": 0.0, "ld_seeded": None, "started": time.time(), "beat": {},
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
    return v


def src_set(name, ok, detail):
    with L:
        S["sources"][name] = {"ok": bool(ok), "detail": str(detail)[:200], "t": time.time()}


def hist_add(t, p):
    with L:
        h = S["hist"]
        if h and t <= h[-1][0]:
            return
        h.append((t, p))
        S["minute_closes"][int(t // 60)] = p
        if len(S["minute_closes"]) > 400:
            for k in sorted(S["minute_closes"])[:-300]:
                del S["minute_closes"][k]


def hist_merge(points):
    """Merge official 1-second BRTI points into history, keeping it sorted by time.
    An official point replaces any other point that sits in the same second."""
    pts = sorted((t, p) for t, p in points if t and p)
    if not pts:
        return 0
    with L:
        by_sec = {}
        for t, p in pts:
            by_sec[int(t)] = (t, p)
        kept = [(t, p) for t, p in S["hist"] if int(t) not in by_sec]
        merged = sorted(kept + list(by_sec.values()), key=lambda z: z[0])
        out = []
        for tp in merged:
            if out and tp[0] == out[-1][0]:
                continue
            out.append(tp)
        S["hist"] = deque(out[-9000:], maxlen=9000)
        for t, p in pts:
            S["minute_closes"][int(t // 60)] = p
        S["official_secs"] = S.get("official_secs", set()) | set(by_sec)
        if len(S["official_secs"]) > 12000:
            S["official_secs"] = set(sorted(S["official_secs"])[-9000:])
    return len(pts)


def hist_append_official(points):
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
    return out


def slope(points):
    n = len(points)
    if n < 3:
        return 0.0
    t0 = points[0][0]
    xs = [p[0] - t0 for p in points]
    ys = [p[1] for p in points]
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((a - mx) ** 2 for a in xs)
    if sxx <= 0:
        return 0.0
    return sum((a - mx) * (b - my) for a, b in zip(xs, ys)) / sxx

# ----------------------------------------------------------------------------- data: BRTI
def seed_history():
    try:
        ch = read_json_file(CFG["screener_chart_file"])
        ts, br = ch.get("t") or [], ch.get("brti") or []
        n = hist_merge([(fnum(t), fnum(p)) for t, p in zip(ts, br)])
        log(f"seeded {n} BRTI points from screener chart.json (read-only)")
    except Exception as e:
        log(f"seed from screener chart failed: {e!r}")


def seed_live_data(event_ticker):
    """Seed 1-minute closes from Kalshi public live_data candles (for realized vol)."""
    try:
        d = kget(f"/live_data/events/{event_ticker}", 8)
        det = (d.get("live_data") or {}).get("details") or {}
        n = 0
        with L:
            for c in ((det.get("candlesticks") or {}).get("1M") or []):
                t = parse_ts(c.get("open_ts_ms") or c.get("open_ts"))
                v = fnum(c.get("close"))
                if t and v:
                    k = int(t // 60)
                    if k not in S["minute_closes"]:
                        S["minute_closes"][k] = v
                        n += 1
            S["ld_seeded"] = event_ticker
        log(f"seeded {n} 1m closes from Kalshi live_data {event_ticker}")
    except Exception as e:
        log(f"live_data seed failed: {e!r}")


def chart_points():
    """Official 1-second BRTI history from the screener's chart.json (read-only)."""
    ch = read_json_file(CFG["screener_chart_file"])
    out = []
    for t, p in zip(ch.get("t") or [], ch.get("brti") or []):
        t, p = fnum(t), fnum(p)
        if t and p:
            out.append((t, p))
    return out, parse_ts(ch.get("updated_at"))


def live_data_points(ev):
    d = kget(f"/live_data/events/{ev}", 6)
    ts = ((d.get("live_data") or {}).get("details") or {}).get("timeseries") or []
    out = []
    for p in ts:
        pt, pv = parse_ts(p.get("t")), fnum(p.get("v"))
        if pt and pv:
            out.append((pt, pv))
    return out


def add_raw(t, v, src):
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


def fee_refresh():
    now = time.time()
    changed = False
    try:
        s = kget(f"/series/{CFG['series']}", 8).get("series") or {}
        ft, fm = s.get("fee_type"), fnum(s.get("fee_multiplier"))
        if ft:
            FEE["fee_type"] = ft
        if fm is not None:
            FEE["multiplier"] = fm
        FEE["series_fetched_at"] = now
        changed = True
        try:
            fc = kget(f"/series/fee_changes?series_ticker={CFG['series']}", 8)
            FEE["scheduled_changes"] = fc.get("series_fee_change_arr") or []
        except Exception:
            pass
        src_set("kalshi_fee_series", True, f"fee_type={FEE['fee_type']} multiplier={FEE['multiplier']}")
    except Exception as ex:
        src_set("kalshi_fee_series", False, f"cached: {ex!r}")
    if now - (FEE.get("coef_fetched_at") or 0) >= CFG["fee_pdf_refresh_s"]:
        try:
            req = urllib.request.Request("https://kalshi.com/docs/kalshi-fee-schedule.pdf",
                                         headers={"User-Agent": "Mozilla/5.0 (BOSS paper model; fee check)"})
            with urllib.request.urlopen(req, timeout=20) as r:
                body = r.read()
            if body[:4] != b"%PDF":
                raise ValueError("not a PDF (HTTP ok but blocked page)")
            pp = os.path.join(DATADIR, "kalshi-fee-schedule.pdf")
            with open(pp, "wb") as f:
                f.write(body)
            import subprocess
            txt = subprocess.run(["pdftotext", "-layout", pp, "-"], capture_output=True, text=True, timeout=30).stdout
            m = re.search(r"rounds*ups*(s*Ms*xs*([0-9.]+)s*xs*Cs*xs*Ps*xs*(1s*-s*P))", txt)
            if not m:
                raise ValueError("taker formula not found in PDF")
            FEE["coef"] = float(m.group(1))
            mk = re.findall(r"rounds*ups*(s*Ms*xs*([0-9.]+)", txt)
            if len(mk) > 1:
                FEE["maker_coef"] = float(mk[1])
            FEE["coef_fetched_at"] = now
            changed = True
            src_set("kalshi_fee_pdf", True, f"taker coef {FEE['coef']} from fee-schedule PDF")
        except Exception as ex:
            FEE["coef_fetched_at"] = now - CFG["fee_pdf_refresh_s"] + 3600  # retry in 1h
            src_set("kalshi_fee_pdf", False, f"using cached coef {FEE['coef']}: {ex!r}"[:200])
    ok_series = FEE.get("series_fetched_at") and now - FEE["series_fetched_at"] < 2 * CFG["fee_refresh_s"]
    FEE["cached"] = not ok_series
    FEE["formula"] = f"fee = round up({FEE['multiplier']:g} x {FEE['coef']:g} x C x P x (1-P)), rounded up to a centicent ($0.0001)"
    FEE["detail"] = ("LIVE series fees " + phx(FEE["series_fetched_at"]).strftime("%H:%M MST") if ok_series else "CACHED (series fetch failed)") +         "; coef " + ("from PDF " + phx(FEE["coef_fetched_at"]).strftime("%b %d %H:%M MST") if FEE.get("coef_fetched_at") and S["sources"].get("kalshi_fee_pdf", {}).get("ok") else "cached (verified 2026-12-13)")
    if FEE["fee_type"] not in ("quadratic", "quadratic_with_maker_fees"):
        FEE["detail"] += f"; WARNING unknown fee_type {FEE['fee_type']} - using quadratic formula"
    if changed:
        try:
            with open(FEE_FILE, "w") as f:
                json.dump({k: v for k, v in FEE.items() if k != "cached"}, f, indent=1)
        except Exception:
            pass


def _set_brti():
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


def _mid(bid, ask):
    b, a = fnum(bid), fnum(ask)
    return (a + b) / 2 if a and b else None


EXCH = {
    "coinbase": ("https://api.exchange.coinbase.com/products/BTC-USD/ticker", lambda d: _mid(d.get("bid"), d.get("ask"))),
    "kraken": ("https://api.kraken.com/0/public/Ticker?pair=XBTUSD",
               lambda d: (lambda r: _mid(r["b"][0], r["a"][0]))(list(d["result"].values())[0])),
    "bitstamp": ("https://www.bitstamp.net/api/v2/ticker/btcusd/", lambda d: _mid(d.get("bid"), d.get("ask"))),
    "gemini": ("https://api.gemini.com/v1/pubticker/btcusd", lambda d: _mid(d.get("bid"), d.get("ask"))),
}
POOL = cf.ThreadPoolExecutor(max_workers=6)


def composite_once():
    def one(name):
        url, fn = EXCH[name]
        try:
            return name, fn(get_json(url, 5)), None
        except Exception as e:
            return name, None, repr(e)[:120]
    res = list(POOL.map(one, EXCH))
    vals = {n: v for n, v, _ in res if v}
    for n, v, err in res:
        src_set("exch_" + n, v is not None, "ok" if v else err)
    if not vals:
        return
    srt = sorted(vals.values())
    med = srt[len(srt) // 2] if len(srt) % 2 else (srt[len(srt) // 2 - 1] + srt[len(srt) // 2]) / 2
    kept = {n: v for n, v in vals.items() if abs(v / med - 1) <= 0.0015}
    comp = sum(kept.values()) / len(kept)
    with L:
        S["composite"], S["composite_t"], S["exch"] = comp, time.time(), vals
        S["coinbase"] = vals.get("coinbase")

# ----------------------------------------------------------------------------- data: Kalshi market + order flow
def strike_of(m):
    v = fnum(m.get("floor_strike"))
    if v and v > 0:
        return v, "Kalshi floor_strike"
    v = fnum(m.get("cap_strike"))
    if v and v > 0:
        return v, "Kalshi cap_strike"
    sub = (m.get("yes_sub_title") or "").replace(",", "")
    mm = re.search(r"\$\s*([0-9]+(?:\.[0-9]+)?)", sub)
    if mm:
        return float(mm.group(1)), "Kalshi yes_sub_title"
    return None, "unavailable"


IN_CLOSE_WRITE, IN_MOVED_TO = 0x00000008, 0x00000080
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
    mids = pr.get("mids") or {}
    if now - t <= 4:
        for vn, key in (("binance", "binance_spot"), ("bybit", "bybit"), ("coinbase", "coinbase")):
            mv = fnum(mids.get(key))
            if mv and now - VSTAT[vn]["last"] > 5:
                sec = int(min(t, now))
                if sec not in VS[vn]:
                    VS[vn][sec] = [mv, 0.0, 0.0, 0.0]
                VSTAT[vn]["fallback"] = now
    sc, it = fl.get("scores") or {}, fl.get("interp") or {}
    if now - t <= 20 and sc.get("bull") is not None:
        flags = []
        for a in fl.get("active") or []:
            if not isinstance(a, dict) or a.get("stage") not in ("watch", "confirmed"):
                continue
            dr = str(a.get("dir") or "").lower()
            dr = "down" if dr in ("down", "bear", "short", "-1", "sell") else ("up" if dr in ("up", "bull", "long", "1", "buy") else None)
            if dr:
                flags.append({"dir": dr, "text": f"{a.get('label') or a.get('pid')} ({a.get('stage')})"[:60]})
        sf = {"bias": (fnum(sc.get("bull")) or 0) / 100 - (fnum(sc.get("bear")) or 0) / 100,
              "headline": it.get("headline") or it.get("condition"), "strength": fnum(it.get("strength")), "t": t, "flags": flags}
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
                    nm = buf[i + 16:i + 16 + ln].split(b"\0", 1)[0].decode("utf-8", "ignore")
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


def clock_once():
    """Measure box-clock minus exchange (Coinbase /time) offset, RTT-corrected. The box clock runs ~3 s fast; exchange
    timestamps are shifted onto the box clock with this offset so data-age numbers are real. Never touches the system clock."""
    t0 = time.time()
    try:
        d = get_json("https://api.exchange.coinbase.com/time", 4)
    except Exception as ex:
        src_set("clock_skew", False, f"offset check failed, keeping last value: {ex!r}")
        return
    t1 = time.time()
    ep = fnum(d.get("epoch"))
    if not ep or t1 - t0 > 1.0:
        return
    off = (t0 + t1) / 2 - ep
    with L:
        h = S.setdefault("skew_hist", deque(maxlen=7))
        h.append(off)
        S["clock_skew"] = sorted(h)[len(h) // 2]
    src_set("clock_skew", True, f"box clock is {S['clock_skew'] * 1000:+.0f} ms vs Coinbase /time (rtt {(t1 - t0) * 1000:.0f} ms)")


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
                        ts = parse_ts(d.get("time"))
                        with L:
                            sk = S.get("clock_skew")
                        ts = (ts + sk) if (ts and sk is not None) else now  # exchange time on the box clock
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


# ----------------------------------------------------------------------------- data: multi-venue trades (confirmed-move SHADOW model)
# Public trade WebSockets, read-only, no keys. One in-memory store per venue: {box-clock second: [last px, taker buy BTC,
# taker sell BTC, total BTC]} (exchange timestamps mapped onto the box clock with the measured skew). Pruned to venue_keep_s.
VS = {n: {} for n in ("coinbase", "binance", "kraken", "bitstamp", "bybit", "okx")}
VSTAT = {n: {"ok": False, "n": 0, "last": 0.0, "detail": "starting", "url": None, "lag_ms": None} for n in VS}
VENUE_WS = {  # OKX: port 8443 is reset from this box, 443 works
    "coinbase": ("wss://ws-feed.exchange.coinbase.com", {"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["matches"]}),
    "binance": ("wss://data-stream.binance.vision/ws/btcusdt@aggTrade", None),
    "kraken": ("wss://ws.kraken.com/v2", {"method": "subscribe", "params": {"channel": "trade", "symbol": ["BTC/USD"], "snapshot": False}}),
    "bitstamp": ("wss://ws.bitstamp.net", {"event": "bts:subscribe", "data": {"channel": "live_trades_btcusd"}}),
    "bybit": ("wss://stream.bybit.com/v5/public/spot", {"op": "subscribe", "args": ["publicTrade.BTCUSDT"]}),
    "okx": ("wss://ws.okx.com/ws/v5/public", {"op": "subscribe", "args": [{"channel": "trades", "instId": "BTC-USDT"}]}),
}


def vs_add(name, ts_ex, px, qty, buy):
    now = time.time()
    sk = S.get("clock_skew")
    t = (ts_ex + sk) if (ts_ex and sk is not None) else now
    t = min(t, now)
    sec = int(t)
    st = VS[name]
    a = st.get(sec)
    if a is None:
        st[sec] = a = [px, 0.0, 0.0, 0.0]
    a[0] = px
    if buy:
        a[1] += qty
    else:
        a[2] += qty
    a[3] += qty
    v = VSTAT[name]
    v["n"] += 1
    v["last"] = now
    v["lag_ms"] = round(max(0.0, now - t) * 1000)


def _vparse(name, d):
    """-> list of (exchange ts seconds, px, qty BTC, taker_is_buy)."""
    out = []
    if name == "coinbase":
        if d.get("type") == "match":  # 'side' is the MAKER side -> taker buy when maker side is 'sell'
            out.append((parse_ts(d.get("time")), fnum(d.get("price")), fnum(d.get("size")), d.get("side") == "sell"))
    elif name == "binance":
        if d.get("e") == "aggTrade":  # m = buyer is maker -> taker sell
            out.append(((d.get("T") or 0) / 1000.0, fnum(d.get("p")), fnum(d.get("q")), not d.get("m")))
    elif name == "kraken":
        if d.get("channel") == "trade" and d.get("type") == "update":
            for x in d.get("data") or []:
                out.append((parse_ts(x.get("timestamp")), fnum(x.get("price")), fnum(x.get("qty")), x.get("side") == "buy"))
    elif name == "bitstamp":
        if d.get("event") == "trade":
            x = d.get("data") or {}
            out.append(((fnum(x.get("microtimestamp")) or 0) / 1e6, fnum(x.get("price")), fnum(x.get("amount")), x.get("type") == 0))
    elif name == "bybit":
        if str(d.get("topic", "")).startswith("publicTrade"):
            for x in d.get("data") or []:
                out.append(((x.get("T") or 0) / 1000.0, fnum(x.get("p")), fnum(x.get("v")), x.get("S") == "Buy"))
    elif name == "okx":
        if (d.get("arg") or {}).get("channel") == "trades":
            for x in d.get("data") or []:
                out.append(((fnum(x.get("ts")) or 0) / 1000.0, fnum(x.get("px")), fnum(x.get("sz")), x.get("side") == "buy"))
    return out


async def _venue(name, url, sub):
    import websockets
    back = 1.0
    while True:
        try:
            async with websockets.connect(url, open_timeout=10, ping_interval=20, max_size=2 ** 22) as ws:
                if sub:
                    await ws.send(json.dumps(sub))
                VSTAT[name].update(url=url, detail="connected")
                back = 1.0
                lastping = time.time()
                while True:
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=20)
                    except asyncio.TimeoutError:
                        msg = None  # quiet venue (e.g. Bitstamp): keep the socket; WS keepalive pings detect a dead link
                    if name in ("bybit", "okx") and time.time() - lastping > 20:
                        await ws.send('{"op":"ping"}' if name == "bybit" else "ping")
                        lastping = time.time()
                    if msg is None:
                        continue
                    if not isinstance(msg, str) or msg in ("pong",):
                        continue
                    try:
                        d = json.loads(msg)
                    except ValueError:
                        continue
                    if not isinstance(d, dict):
                        continue
                    for ts, px, q, buy in _vparse(name, d):
                        if px and q:
                            vs_add(name, ts, px, q, buy)
        except Exception as ex:
            VSTAT[name].update(ok=False, detail=f"reconnecting in {back:.0f}s: {ex!r}"[:160])
            await asyncio.sleep(back)
            back = min(60.0, back * 2)


def venues_ws():
    """All venue trade sockets on one asyncio loop (own thread). The Coinbase ticker socket that feeds the raw-spot
    reference is untouched; this is a separate 'matches' socket for trade sizes."""
    try:
        import websockets  # noqa: F401
    except Exception as e:
        for n in VSTAT:
            VSTAT[n]["detail"] = f"websockets module missing: {e!r}"
        return

    async def run():
        await asyncio.gather(*[_venue(n, u, sub) for n, (u, sub) in VENUE_WS.items()])
    asyncio.run(run())


def venues_status_once():
    now = time.time()
    for n, v in VSTAT.items():
        fresh = now - v["last"] <= 15
        v["ok"] = fresh
        fb = now - v.get("fallback", 0) <= 10
        det = (f"live: {v['n']:,} trades, last {now - v['last']:.1f}s ago, exch->box {v['lag_ms']} ms" if fresh
               else (v["detail"] if v["n"] == 0 else f"stale {now - v['last']:.0f}s; {v['detail']}"))
        if fb:
            det += " (price fallback: screener flow.json mid)"
        src_set("venue_" + n, fresh or fb, det)
    cut = int(now) - int(CFG["venue_keep_s"])
    for st in VS.values():
        try:
            for k in [k for k in list(st) if k < cut]:
                st.pop(k, None)
        except RuntimeError:
            pass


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


# ----------------------------------------------------------------------------- data: regime (BTC only)
def klines(interval, limit):
    try:
        d = get_json(f"https://data-api.binance.vision/api/v3/klines?symbol=BTCUSDT&interval={interval}&limit={limit}", 8)
        src_set("regime_klines", True, "Binance BTCUSDT klines (data-api.binance.vision)")
        return [(r[0] / 1000, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])) for r in d], "Binance BTCUSDT"
    except Exception as e:
        mins = {"4h": 240, "5m": 5}[interval]
        d = get_json(f"https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval={mins}", 8)
        rows = list(d["result"].values())[0]
        src_set("regime_klines", True, f"Kraken XBTUSD OHLC (Binance failed: {e!r})"[:200])
        return [(float(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[6])) for r in rows][-limit:], "Kraken XBTUSD"


def ema(vals, n):
    k, e, out = 2 / (n + 1), vals[0], []
    for v in vals:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def regime_once():
    now = time.time()
    k4, s4 = klines("4h", 80)
    k5, s5 = klines("5m", 300)
    price = k5[-1][4]  # same-venue price for regime comparisons
    e = ema([r[4] for r in k4], 20)
    rising = e[-1] > e[-2]
    trend = 1 if (price > e[-1] and rising) else (-1 if (price < e[-1] and not rising) else 0)
    day0 = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    rows = [r for r in k5 if r[0] >= day0] or k5[-12:]
    vv = sum(r[5] for r in rows)
    vwap = sum((r[2] + r[3] + r[4]) / 3 * r[5] for r in rows) / vv if vv else price
    vpos = clamp((price - vwap) / (0.0015 * price), -1, 1)
    last30 = [r for r in k5 if r[0] >= now - 1800]
    hi = max([r[2] for r in last30] + [price]); lo = min([r[3] for r in last30] + [price])
    rng = hi - lo
    s60 = slope(hist_since(now - 60))
    pull, tag = 0.0, "no pullback / zone tap"
    if rng > 0:
        pos = (price - lo) / rng
        if trend >= 0 and pos <= 0.25 and s60 > 0:
            pull, tag = 1.0, "demand-zone tap (bouncing off 30m low)"
        elif trend > 0 and pos <= 0.6 and s60 > 0:
            pull, tag = 0.6, "30m pullback being bought"
        elif trend <= 0 and pos >= 0.75 and s60 < 0:
            pull, tag = -1.0, "supply tap (rejecting 30m high)"
        elif trend < 0 and pos >= 0.4 and s60 < 0:
            pull, tag = -0.6, "30m bounce being sold"
    score = 0.5 * trend + 0.3 * vpos + 0.2 * pull
    # horizon-consistent vol reference: BRTI is smoothed at 1-minute scale, so use 5m-bar vol (per sqrt-minute)
    rets = [math.log(b[4] / a[4]) for a, b in zip(k5, k5[1:]) if a[4] > 0]
    def _sd(v):
        if len(v) < 6:
            return None
        m_ = sum(v) / len(v)
        return math.sqrt(sum((z - m_) ** 2 for z in v) / (len(v) - 1))
    vs = [v for v in (_sd(rets[-288:]), _sd(rets[-12:])) if v]
    if vs:
        with L:
            S["vol_ref_1m"] = math.sqrt(sum(v * v for v in vs) / len(vs)) / math.sqrt(5)
    tr_txt = {1: "4H UP (above rising 20EMA)", -1: "4H DOWN (below falling 20EMA)", 0: "4H mixed"}[trend]
    with L:
        S["regime"] = {"score": score, "parts": {"trend_4h": trend, "ema20_4h": round(e[-1], 2), "ema_rising": rising,
                                                 "vwap": round(vwap, 2), "vwap_pos": round(vpos, 2), "pullback": pull,
                                                 "source": s4},
                       "detail": f"{tr_txt}; {'above' if price >= vwap else 'below'} VWAP; {tag}", "t": now}

# ----------------------------------------------------------------------------- model
def _sigma_slow(now):
    """Pre-upgrade estimate: 1-minute-close realized vol blended with the Binance 5m-bar reference (used as the floor anchor)."""
    with L:
        mc = dict(S["minute_closes"])
    cur = int(now // 60)
    keys = sorted(k for k in mc if cur - 75 <= k < cur)
    rets = [math.log(mc[b] / mc[a]) for a, b in zip(keys, keys[1:]) if b - a == 1 and mc[a] > 0]

    def sd(v):
        if len(v) < 5:
            return None
        m = sum(v) / len(v)
        return math.sqrt(sum((z - m) ** 2 for z in v) / (len(v) - 1))
    vals = [v for v in (sd(rets[-60:]), sd(rets[-15:])) if v]
    s1m = math.sqrt(sum(v * v for v in vals) / len(vals)) if vals else 0.0004
    with L:
        vref = S.get("vol_ref_1m")
    return max(s1m, CFG["sigma_floor_bps_1m"] / 1e4, vref or 0.0)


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
    return s1m, s1m * price / math.sqrt(60)


def activity_ratio(now):
    """Market activity now vs its recent norm (1.0 = normal). Kalshi 2-min taker volume and BRTI tick movement."""
    ratios = []
    with L:
        vh = list(S.get("vol2m_hist") or [])
    if len(vh) >= 24:
        past = sorted(v for t, v in vh if t < now - 60)
        if past:
            med = past[len(past) // 2]
            if med > 0:
                ratios.append(vh[-1][1] / med)
    with L:
        ac = S.get("act_cache")
    if ac and ac[0] == int(now):
        return ac[1], ac[2]
    h = hist_since(now - 1800)
    if len(h) >= 300:
        dif = [abs(b[1] - a[1]) for a, b in zip(h, h[1:])]
        recent = dif[-60:]
        base = sorted(dif)[len(dif) // 2] if dif else 0
        mean_all = sum(dif) / len(dif)
        if mean_all > 0:
            ratios.append((sum(recent) / len(recent)) / mean_all)
    if not ratios:
        res = (1.0, "activity unknown (no history yet) - treated as normal")
    else:
        r = sum(ratios) / len(ratios)
        res = (r, f"activity {r:.2f}x normal")
    with L:
        S["act_cache"] = (int(now), res[0], res[1])
    return res


def settle_lock(now, mk, braw, sig):
    """Late-window settlement probability.
    Kalshi: YES iff simple avg of the 60 BRTI seconds before close >= strike (strike = same 60s avg before open).
    Kalshi's live_data value is itself that rolling 60s average, so at second tl inside the window:
      observed window sum = 60*S(tl) - sum(raw BRTI over pre-window seconds still inside S(tl)).
    The pre-window raw seconds are estimated (Coinbase+basis); a basis error cancels against the same error in
    the projected remaining seconds, so the lock estimate is exact at 100% locked."""
    K, C = mk["strike"], mk["close"]
    W0 = int(C) - 60
    with L:
        hl = S["hist"][-1] if S["hist"] else None
    err2 = CFG["raw_est_err_usd"] ** 2
    tl = int(hl[0]) if hl else int(now)
    if tl < W0 or hl is None:
        tau = max(0.0, W0 - now)
        var = sig ** 2 * tau + sig ** 2 * 20.5 + err2
        sd = math.sqrt(var)
        p = 1 - ncdf((K - braw) / sd)
        return {"phase": "PROJECTING", "locked_pct": 0.0, "k": 0, "r": 60, "obs_avg": None, "req_avg": K,
                "p_lock": p, "mean": braw, "sd": sd, "starts_in": max(0.0, W0 - now)}
    k = min(60, tl - W0 + 1)
    r = 60 - k
    S_last = hl[1]
    rs = raw_state()
    pre_secs = list(range(tl - 59, W0))
    if pre_secs:
        if rs:
            ps = _per_sec(rs["rs"], pre_secs[0], pre_secs[-1])
            pre = [ps.get(s, rs["raw"] - rs["basis"]) + rs["basis"] for s in pre_secs]
        else:
            pre = [S_last] * len(pre_secs)
    else:
        pre = []
    obs_sum = 60 * S_last - sum(pre)
    obs_avg = obs_sum / k
    if r <= 0:
        F = S_last
        return {"phase": "LOCKED", "locked_pct": 100.0, "k": 60, "r": 0, "obs_avg": F, "req_avg": None,
                "p_lock": 1.0 if F >= K else 0.0, "mean": F, "sd": 0.0, "starts_in": 0.0}
    req = (60 * K - obs_sum) / r
    sd_rem = math.sqrt(sig ** 2 * r / 3.0 + err2 * 0.25)
    p = 1 - ncdf((req - braw) / sd_rem)
    meanF = (obs_sum + r * braw) / 60
    return {"phase": "AVERAGING", "locked_pct": 100.0 * k / 60, "k": k, "r": r, "obs_avg": obs_avg, "req_avg": req,
            "p_lock": p, "mean": meanF, "sd": sd_rem * r / 60, "starts_in": 0.0}


def shadow_compute(now, mk, T, pA, pre, c_raw, e_raw, unc, sd, near, braw, avg60, sig, rev, rev_detail, pcross, d, fresh):
    """Confirmed-move SHADOW model (confirm.py): same core A and crossover B; D' = confirmed raw-spot move x confirmation x
    volume factor; E weight cf_e_weight (0); F only when the confirmed spot direction agrees; C' = cf_flow_w_old*C +
    cf_flow_w_ex*exchange flow. Early warnings are vetoes / confidence caps on the SHADOW call only."""
    B, Cc, D, E, F = pre
    sec = int(now)
    c = S.get("cf_cache")
    if c and c[0] == sec:
        cf = c[1]
    else:
        t0 = time.time()
        cf = CFM.confirm(VS, sec, sig, CFG)
        cf["fb"] = list(CFM.failed_breakout(VS["coinbase"], sec, CFG))
        if cf["burst"]:
            S["burst"] = (now, cf["burst"], max(cf["burst_buy10"], cf["burst_sell10"]))
        cf["calc_ms"] = round((time.time() - t0) * 1000, 2)
        S["cf_cache"] = (sec, cf)
    bst = S.get("burst")
    bact, bq = (bst[1], bst[2]) if bst and now - bst[0] <= CFG["cf_burst_hold_s"] else (0, 0.0)
    sf = S.get("sflow")
    scr = {"bias100": sf["bias"] * 100, "flags": sf.get("flags") or []} if sf and now - sf["t"] <= 20 else None
    WL = CFM.warnings(cf, braw, avg60, cf.get("fb"), scr, bact, bq, CFG)
    sh = CFM.shadow_inputs(cf, pA, B, c_raw, F, e_raw, unc, T, sd, near, CFG)
    p_up_s, eff = CFM.blend(pA, B, sh["C"], sh["D"], sh["E"], sh["F"], T, CFG)
    ya = mk["yes_above"]
    p_yes_s = p_up_s if ya else 100 - p_up_s
    rev_s = bool(rev and sh["F"])
    margin = abs(p_yes_s - 50)
    if not fresh:
        lvl, why = 0, "data stale"
    elif rev_s:
        lvl, why = 0, "reversal confirmed by spot: " + rev_detail
    elif margin >= 30 and pcross <= 0.25:
        lvl, why = 2, f"{abs(d):,.0f} USD from strike, cross risk {pcross * 100:.0f}%"
    elif margin >= 15 and pcross <= CFG["cross_lock"]:
        lvl, why = 1, f"{abs(d):,.0f} USD cushion, cross risk {pcross * 100:.0f}%"
    else:
        lvl, why = 0, f"too close to call ({abs(d):,.0f} USD from strike)"
    side_up = p_up_s >= 50
    agree = cf["dir"] == (1 if side_up else -1)
    adj = 0
    if fresh and margin >= 5:
        if cf["dir"] and agree:
            adj = 1 if cf["label"] == "CONFIRMED STRONG" else -1
        elif cf["dir"]:
            adj = -1
        elif cf["agree"] == 1:
            adj = -1
    lvl2 = max(0, min(2, lvl + adj))
    call_side = ("YES" if p_yes_s >= 50 else "NO")
    for w in WL:
        if w["kind"] == "cap" and w["side"] == call_side:
            lvl2 = 0
    adj_txt = {1: "raised: confirmed heavy-volume move with the call", -1: ("lowered: " + (
        "light-volume move" if (cf["dir"] and agree) else ("confirmed move against the call" if cf["dir"] else "single-venue (unconfirmed) move"))), 0: ""}[adj]
    conf_s = ["LOW", "MEDIUM", "HIGH"][lvl2]
    cmin = CFG["call_min_prob"]
    cand = "YES" if p_yes_s >= cmin else ("NO" if p_yes_s <= 100 - cmin else None)
    call_s, call_why = "NO CALL", f"P(YES) {p_yes_s:.0f}% inside {100 - cmin}-{cmin}"
    if cand:
        blk = None
        if not fresh:
            blk = "stale data"
        elif pcross > CFG["cross_lock"]:
            blk = f"cross risk {pcross * 100:.0f}%"
        elif rev_s:
            blk = "reversal confirmed by spot"
        else:
            for w in WL:
                if w["kind"] == "veto" and w["side"] == cand:
                    blk = f"{w['key']}: {w['text']}"
                    break
        if blk:
            call_why = f"LEAN {cand} vetoed ({blk})"
        else:
            call_s, call_why = f"LEAN {cand}", f"P({cand}) {p_yes_s if cand == 'YES' else 100 - p_yes_s:.0f}%"
    cone_strength = cf["strength"] * (1 if agree else (-1 if cf["dir"] else 0))
    inputs = {"A": (pA - 0.5) * 100, **eff}
    return {"p_up": p_up_s, "p_yes": p_yes_s, "inputs": inputs, "conf": conf_s, "conf_base": ["LOW", "MEDIUM", "HIGH"][lvl],
            "conf_reason": why + ((" | " + adj_txt) if adj_txt else ""), "conf_adj": adj, "call": call_s, "call_reason": call_why,
            "warnings": WL, "cf": cf, "cone_strength": round(cone_strength, 3), "d_raw": round(sh["d_raw"], 2), "rev": rev_s,
            "detail": {"D": f"{cf['label']} {cf['agree']}/{cf['avail']} venues, {cf['H']}s move {cf['move_usd']:+.0f} USD, vol x{cf['vol_ratio']:.2f} -> factor {cf['vol_factor']:.2f}",
                       "C": f"{CFG['cf_flow_w_old']:g}xC + {CFG['cf_flow_w_ex']:g}x exch flow (imb {cf['flow_imb']:+.2f})",
                       "E": f"weight {CFG['cf_e_weight']:g}", "F": "kept (spot agrees)" if sh["F"] else ("zeroed: spot does not confirm" if F else "no snap-back")}}


CW = {"cons": None, "mem": None, "tk": None, "last_sec": None, "res": None, "res_sec": None, "err_t": 0.0}


def cross_compute(now, mk, P, bt, sig, SHd):
    """STRIKE-CROSS WARNING (crosswarn.py): P(the 60 s average crosses the strike within 30 s / 60 s), ETA, level
    NONE/WATCH/WARNING/CROSSING with hysteresis. A display + log feature: it never changes P(YES)."""
    sec = int(now)
    if CW["res_sec"] == sec and CW["tk"] == mk["ticker"] and CW["res"] is not None:
        return CW["res"]
    try:
        if CW["tk"] != mk["ticker"]:
            CW["tk"], CW["mem"], CW["res"] = mk["ticker"], CWN.new_mem(), None
        if CW["cons"] is None:
            CW["cons"] = CWN.ConsState(CFM.px_at, list(VS))
        cs = CW["cons"]
        last = CW["last_sec"]
        s0 = sec if (last is None or sec - last > 120) else last + 1
        for s_ in range(s0, sec + 1):
            cs.step(VS, s_)
        CW["last_sec"] = sec
        sk = S.get("clock_skew") or 0.0
        ta = int(bt + sk)                    # official point time on the box clock (stores are keyed on the box clock)
        cf = (SHd or {}).get("cf")
        wl = (SHd or {}).get("warnings") or []
        res = CWN.assess(sec, mk["strike"], P, min(ta, sec), cs.cons, sig, cf, wl, CFG, CW["mem"])
        res["strike"] = mk["strike"]
        res["spot_adj"] = round(res["spot"] + res["corr"], 2) if res.get("spot") is not None else None
        res["spot_k"] = round(res["spot_adj"] - mk["strike"], 2) if res.get("spot_adj") is not None else None
        res["stale"] = (now - bt) > CFG["stale_after_s"]
        res["warm"] = res.get("spot") is None and res["side"] != 0 and abs(res["avg_minus_K"]) <= CFG["cw_zone_usd"]
        sig_txt = []
        if cf and cf.get("dir"):
            sig_txt.append("confirmed %s %s move (%s/%s venues, %+.0f USD/%ss)" % ("up" if cf["dir"] > 0 else "down", "STRONG" if cf.get("label") == "CONFIRMED STRONG" else "LIGHT",
                                                                              cf.get("agree"), cf.get("avail"), cf.get("move_usd", 0), cf.get("H")))
        for w_ in wl:
            wd = -1 if w_["side"] == "YES" else 1
            if res["side"] and wd == -res["side"]:
                sig_txt.append(w_["key"])
        if res.get("spot_across"):
            sig_txt.append("spot already across the strike")
        res["signals"] = sig_txt
        CW["res"], CW["res_sec"] = res, sec
        return res
    except Exception as ex:
        if time.time() - CW["err_t"] > 60:
            CW["err_t"] = time.time()
            log(f"[crosswarn] error {ex!r}")
            traceback.print_exc()
        return None


def compute(now, mk):
    with L:
        P, bt, src = S["brti"], S["brti_t"], S["brti_src"]
        flow, reg = dict(S["flow"]), dict(S["regime"])
        mt = S["market_t"]
    K, C = mk["strike"], mk["close"]
    T = max(0.0, C - now)
    s1m, sig = sigma(now, P)
    rs = raw_state()
    braw = rs["raw"] if rs else P
    # A. core = settlement-window probability (projected before the averaging window, locked inside it)
    LK = settle_lock(now, mk, braw, sig)
    pA = clamp(LK["p_lock"], 1e-6, 1 - 1e-6)
    mean, sd = LK["mean"], max(LK["sd"], 0.01)
    A = (pA - 0.5) * 100
    unc = 4 * pA * (1 - pA)
    d = braw - K
    # B. crossover risk (reflection principle on raw BRTI)
    if T <= 0:
        pcross = 0.0
    elif LK["phase"] == "PROJECTING":
        pcross = min(1.0, 2 * ncdf(-abs(d) / (sig * math.sqrt(T))))
    else:
        pcross = min(1.0, 2 * ncdf(-abs(mean - K) / sd)) if sd > 0.01 else 0.0
    B = -A * CFG["cross_damp"] * pcross
    # C. order flow
    c_raw = clamp(CFG["flow_max_pts"] * flow["edge"] / 0.5, -CFG["flow_max_pts"], CFG["flow_max_pts"])
    Cc = c_raw * unc
    # D. momentum (last 5 min) - scaled by distance/typical-move and by market activity
    p5 = hist_since(now - 300)
    sl = slope(p5) if len(p5) >= 20 else 0.0
    persist = CFG["momentum_persistence"]
    if LK["phase"] == "PROJECTING":
        shift = sl * min(T, 300) * persist
    else:
        shift = sl * persist * (LK["r"] / 2.0) * (LK["r"] / 60.0)
    d_raw = clamp((ncdf((mean + shift - K) / sd) - pA) * 100, -CFG["momentum_cap_pts"], CFG["momentum_cap_pts"])
    m1 = sig * math.sqrt(60)  # typical 1-minute move (USD)
    s_dist = clamp(abs(d) / m1, 0.0, 1.0) if m1 > 0 else 1.0
    act, act_txt = activity_ratio(now)
    s_act = clamp(act, 0.0, 1.0)
    D = clamp(d_raw * s_dist * s_act, -CFG["momentum_cap_pts"], CFG["momentum_cap_pts"])
    # E. regime tilt, capped
    e_raw = clamp(CFG["regime_cap_pts"] * reg.get("score", 0), -CFG["regime_cap_pts"], CFG["regime_cap_pts"])
    E = e_raw * unc
    # F. reversal warning
    rev, rev_detail, f_raw = False, "", 0.0
    win = hist_since(now - 90)
    s60 = sig * math.sqrt(60)
    dS = P - K
    if len(win) >= 10 and T > 0:
        side = 1 if dS >= 0 else -1
        dists = [p - K for _, p in win]
        same = [z * side for z in dists if z * side > 0]
        peak = max(same) if same else 0.0
        snap = peak - abs(dS)
        crossed = any((z >= 0) != (dS >= 0) for z in dists[-20:])
        if peak > 0 and snap >= max(CFG["rev_sigma"] * s60 / 4, CFG["rev_frac"] * peak) and snap >= CFG["rev_min_usd"]:
            rev, rev_detail = True, f"60s-avg snapped back {snap:.0f} USD toward strike in 90s (was {peak:.0f} away)"
            f_raw = -side * min(CFG["reversal_max_pts"], 8 * snap / max(s60, 1e-9))
        elif crossed:
            rev, rev_detail = True, "60s-avg crossed the strike in the last ~20s"
            f_raw = -side * 2.0
    F = f_raw * max(unc, 0.3)
    # D guarantee: near the strike (within one typical 1-min move) D alone can never push past 60/40
    near = abs(d) <= m1
    base = pA * 100 + B + Cc + E + F
    if near:
        D = clamp(D, min(0.0, 40 - base), max(0.0, 60 - base))
    _pre = (B, Cc, D, E, F)  # pre-blend inputs for the shadow model
    # final-3-minute blend: the settlement-window probability drives P(YES)
    late = T <= CFG["late_window_s"]
    if late:
        w = 0.0 if T <= 60 else CFG["late_residual_frac"] * (T - 60) / (CFG["late_window_s"] - 60)
        tot = (B + Cc + D + E + F) * w
        capd = clamp(tot, -CFG["late_residual_max_pts"], CFG["late_residual_max_pts"])
        k = (capd / tot) if tot else 0.0
        B, Cc, D, E, F = (v * w * k if tot else 0.0 for v in (B, Cc, D, E, F))
        mode = f"LATE-WINDOW: settlement lock drives P (residual {w * 100:.0f}% of B-F, cap {CFG['late_residual_max_pts']:.0f} pts)"
    else:
        mode = "FULL MODEL (A-F)"
    p_up = clamp(pA * 100 + B + Cc + D + E + F, 1, 99)
    p_yes = p_up if mk["yes_above"] else 100 - p_up
    p_lock_yes = (pA * 100) if mk["yes_above"] else 100 - pA * 100
    fresh_ = (now - bt) <= CFG["stale_after_s"] and (now - mt) <= 30
    try:
        SH = shadow_compute(now, mk, T, pA, _pre, c_raw, e_raw, unc, sd, near, braw, P, sig, rev, rev_detail, pcross, d, fresh_)
    except Exception as ex:
        SH = None
        if time.time() - S.get("sh_err_t", 0) > 60:
            S["sh_err_t"] = time.time()
            log(f"[shadow] error {ex!r}")
            traceback.print_exc()
    CX = cross_compute(now, mk, P, bt, sig, SH)
    MV = CFG.get("model_version", "current")
    if MV == "confirmed" and SH:
        SH["alt"] = {"label": "PREVIOUS MODEL (current A-F)", "p_up": p_up, "p_yes": p_yes,
                     "inputs": {"A": A, "B": B, "C": Cc, "D": D, "E": E, "F": F}}
        p_up, p_yes = SH["p_up"], SH["p_yes"]
        B, Cc, D, E, F = (SH["inputs"][k] for k in "BCDEF")
        rev = SH["rev"]

    def p_at(h):
        if h >= T:
            return p_yes
        sdh = sig * math.sqrt(h)
        dr = sl * min(h, 300) * persist * s_dist * s_act
        base_ = ncdf((braw + dr - K) / max(sdh, 0.01))
        u = 4 * base_ * (1 - base_)
        v = clamp(base_ * 100 + (c_raw + e_raw + f_raw) * u, 1, 99)
        return v if mk["yes_above"] else 100 - v
    p1m, p2m, p5m, p10m = p_at(60), p_at(120), p_at(300), p_at(600)
    mid = K + sd * ninv(p_up / 100)
    rng = {"lo": mid - 1.645 * sd, "mid": mid, "hi": mid + 1.645 * sd, "lo50": mid - 0.674 * sd, "hi50": mid + 0.674 * sd}
    fresh = (now - bt) <= CFG["stale_after_s"] and (now - mt) <= 30
    margin = abs(p_yes - 50)
    if not fresh:
        conf, why = "LOW", "data stale - BRTI or Kalshi feed is late"
    elif rev:
        conf, why = "LOW", "reversal warning: " + rev_detail
    elif margin >= 30 and pcross <= 0.25:
        conf, why = "HIGH", f"BRTI {abs(d):,.0f} USD {'above' if d >= 0 else 'below'} strike with {int(T // 60)}m{int(T % 60):02d}s left; cross risk {pcross * 100:.0f}%"
    elif margin >= 15 and pcross <= CFG["cross_lock"]:
        conf, why = "MEDIUM", f"{abs(d):,.0f} USD cushion, cross risk {pcross * 100:.0f}% - not locked in yet"
    else:
        conf, why = "LOW", f"too close to call: {abs(d):,.0f} USD from strike, cross risk {pcross * 100:.0f}%"
    if MV == "confirmed" and SH:
        conf, why = SH["conf"], SH["conf_reason"]
    # probability cone (visual) consistent with model
    cone = []
    if T > 0:
        n = 36
        for i in range(n + 1):
            tau = T * i / n
            if T > 60 and tau <= T - 60:
                sdt = sig * math.sqrt(tau)
            elif T > 60:
                a = sig * math.sqrt(T - 60)
                sdt = a + (sd - a) * (tau - (T - 60)) / 60
            else:
                sdt = sd * (tau / T) ** 1.5
            mt_ = P + (mid - P) * (tau / T)
            cone.append({"t": now + tau, "mid": mt_, "lo50": mt_ - 0.674 * sdt, "hi50": mt_ + 0.674 * sdt,
                         "lo90": mt_ - 1.645 * sdt, "hi90": mt_ + 1.645 * sdt})
    pts = []
    for lab, h, pv in (("+1m", 60, p1m), ("+2m", 120, p2m), ("+5m", 300, p5m), ("+10m", 600, p10m), ("SETTLE", T, p_yes)):
        if h < T or lab == "SETTLE":
            tt = now + min(h, T)
            pts.append({"label": lab, "t": tt, "price": P + (mid - P) * (min(h, T) / T if T > 0 else 1), "p": round(pv)})
    ya, na = mk.get("yes_ask"), mk.get("no_ask")
    return {
        "ts": now, "status": "LIVE", "ticker": mk["ticker"], "strike": K, "brti": P, "brti_age_s": round(now - bt, 1),
        "data_source": src, "secs_left": int(T), "dist": d, "sigma_1m_bps": round(s1m * 1e4, 2), "vol": dict(S.get("vol") or {}),
        "inputs": {"A": A, "B": B, "C": Cc, "D": D, "E": E, "F": F}, "model_mode": mode, "late": late,
        "raw_brti": braw, "basis": rs["basis"] if rs else None, "dist_raw": d,
        "lock": {**LK, "p_lock_yes": p_lock_yes}, "activity": round(act, 2),
        "input_detail": {
            "A": f"{LK['phase'].lower()}: settle est {mean:,.2f}, sd {sd:,.1f} -> P(UP) {pA * 100:.1f}%",
            "B": f"P(cross) {pcross * 100:.0f}% damps core by {abs(B):.1f} pts",
            "C": f"{flow['side']} edge {flow['edge']:+.2f}, strength {flow['strength']}",
            "D": f"5m slope {sl * 60:+.1f}/min x dist {s_dist:.2f} x act {s_act:.2f}" + (" [near-strike 60/40 guard]" if near else ""),
            "E": reg.get("detail", ""),
            "F": rev_detail or "no snap-back toward strike",
        },
        "p_up": p_up, "p_yes": p_yes, "p_no": 100 - p_yes, "p_1m": p1m, "p_2m": p2m, "p_5m": p5m, "p_10m": p10m, "p_cross": pcross,
        "range": rng, "confidence": conf, "conf_reason": why, "reversal": rev, "rev_detail": rev_detail,
        "fresh": fresh, "cone": cone, "points": pts, "flow": flow, "regime": reg,
        "edge_yes": (p_yes - ya * 100) if ya else None, "edge_no": ((100 - p_yes) - na * 100) if na else None,
        "shadow": SH, "model_version": MV, "warnings": (SH or {}).get("warnings") or [],
        "confirm": (SH or {}).get("cf"), "cone_strength": (SH or {}).get("cone_strength"), "cross": CX,
    }

# ----------------------------------------------------------------------------- events / trades / logging
def add_event(ts, ticker, kind, side, price, p_yes, reason):
    x("INSERT INTO events(ts,ticker,kind,side,price,p_yes,reason) VALUES(?,?,?,?,?,?,?)",
      (ts, ticker, kind, side, price, p_yes, reason))
    EVT["v"] += 1
    fp = os.path.join(LOGDIR, "events.csv")
    new = not os.path.exists(fp)
    with open(fp, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time_phx", "ticker", "kind", "side", "brti", "p_yes", "reason"])
        w.writerow([phx_str(ts), ticker, kind, side, r2(price), r2(p_yes, 1), reason])
    log(f"EVENT {kind} {side or ''} {ticker} p_yes={p_yes:.0f} :: {reason}")


CSVL = threading.RLock()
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
    rows = q("SELECT * FROM minute_log WHERE time_phx LIKE ? ORDER BY ts", (day + "%",))
    fp = os.path.join(LOGDIR, f"minute_log_{day}.csv")
    tmp = fp + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(MIN_COLS)
        for r in rows:
            w.writerow([r.get(c) for c in MIN_COLS])
    os.replace(tmp, fp)


def write_trades_csv():
    rows = q("SELECT * FROM trades ORDER BY entry_ts")
    cols = ["id", "ticker", "side", "qty", "entry_ts", "entry_price", "entry_fee", "p_entry", "edge", "exit_ts", "exit_price",
            "exit_fee", "exit_reason", "result", "settle_price", "pnl", "closed_ts", "status", "nitro"]
    fp = os.path.join(LOGDIR, "paper_trades.csv")
    with open(fp + ".tmp", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["entry_time_phx"] + cols)
        for r in rows:
            w.writerow([phx_str(r["entry_ts"])] + [r.get(c) for c in cols])
    os.replace(fp + ".tmp", fp)


def entry_floor():
    """floor65: minimum buy price for the side being bought (0 = off)."""
    try:
        return float(CFG.get("min_entry_price") or 0)
    except Exception:
        return 0.0


def below_entry_floor(px):
    f = entry_floor()
    try:
        return f > 0 and px is not None and float(px) < f - 1e-9
    except Exception:
        return False


def floor_skip(now, mk, side, px, what="buy"):
    """floor65: log a below-floor buy skip once per window/side/what (not every tick)."""
    seen = W.setdefault("floor_skip_logged", set())
    k = (mk["ticker"], side, what)
    if k in seen:
        return
    seen.add(k)
    add_event(now, mk["ticker"], "SKIP", side, S.get("brti"), W.get("last_p_yes", 0) or 0,
              f"SKIP {what} {side} @ {px * 100:.0f}c < {entry_floor() * 100:.0f}c floor")


def open_trade(ticker):
    """The window's current paper trade: the OPEN one if there is one, else the most recent (closed) trade of the window, else None.
    A window can hold several trades (multi-trade, Dec 14, 2026); only one can be open at a time."""
    r = q("SELECT * FROM trades WHERE ticker=? AND status='open' ORDER BY id DESC LIMIT 1", (ticker,))
    if r:
        return r[0]
    r = q("SELECT * FROM trades WHERE ticker=? ORDER BY id DESC LIMIT 1", (ticker,))
    return r[0] if r else None


def window_trades(ticker):
    return q("SELECT * FROM trades WHERE ticker=? ORDER BY id", (ticker,))


NITRO_DEFAULT = {"side": "no", "min_ask": 0.65, "max_ask": 0.85, "max_secs_left": 600, "min_edge": 8}


def nitro_flag(now, mk, side, ask, edge):
    """NITRO (Dec 16, 2026): LABEL ONLY. 1 when a paper entry matches BOSS's best setup:
    side NO, original ask 65-85c inclusive, <= 10 min left at entry, edge >= 8 pts (params in config "nitro").
    Never affects buys, exits, sizing or the demo/live mirrors."""
    try:
        cfg = dict(NITRO_DEFAULT)
        cfg.update(CFG.get("nitro") or {})
        want = str(cfg.get("side") or "no").upper()
        if want != "ANY" and str(side).upper() != want:
            return 0
        if ask is None or edge is None or not mk or mk.get("close") is None:
            return 0
        secs = float(mk["close"]) - float(now)
        if float(cfg["min_ask"]) - 1e-9 <= float(ask) <= float(cfg["max_ask"]) + 1e-9 \
                and secs <= float(cfg["max_secs_left"]) + 1e-9 and float(edge) >= float(cfg["min_edge"]) - 1e-9:
            return 1
        return 0
    except Exception:
        return 0


def paper_entry(now, mk, side, p_side, ask, edge, flip=None):
    fee = kfee(ask)
    if below_entry_floor(ask):  # floor65: entries and flip buys
        floor_skip(now, mk, side, ask, "buy")
        return
    if q("SELECT 1 FROM trades WHERE ticker=? AND status='open'", (mk["ticker"],)):
        return  # one open side at a time
    prev = window_trades(mk["ticker"])
    nitro = nitro_flag(now, mk, side, ask, edge)  # NITRO label only
    x("INSERT INTO trades(ticker,side,qty,entry_ts,entry_price,entry_fee,p_entry,edge,status,nitro) VALUES(?,?,?,?,?,?,?,?,?,?)",
      (mk["ticker"], side, CFG["contracts"], now, ask, fee, p_side, edge, "open", nitro))
    W.pop("last_add_ts", None)  # add-on gap counts from this trade's own entry
    W["trade"] = open_trade(mk["ticker"])
    W.pop("flat_exit_logged", None)
    DEMO.on_buy("ENTRY", mk["ticker"], side)
    LIVE.on_buy("ENTRY", mk["ticker"], side)
    re_ = ""
    if flip:
        re_ = f" [FLIP {flip}]"
    elif prev:
        p_ = prev[-1]
        re_ = f" [re-entry #{len(prev) + 1} this window: {'flip from' if p_['side'] != side else 'same side as'} {p_['side']}]"
    add_event(now, mk["ticker"], "ENTRY", side, S["brti"], W.get("last_p_yes", 0),
              f"PAPER buy 1 {side} @ {ask * 100:.0f}c (fee {fee * 100:.2f}c), edge {edge:+.1f} pts > required {required_edge(ask, mk.get('yes_bid') if side == 'YES' else mk.get('no_bid')) or 0:.1f}" + re_)
    if nitro:
        try:
            log(f"NITRO {side} {mk['ticker']} @ {ask * 100:.1f}c edge {edge:+.1f} left {float(mk['close']) - float(now):.0f}s (label only)")
        except Exception:
            pass
    write_trades_csv()


def paper_exit(now, mk, reason):
    t = W.get("trade")
    if not t or t["status"] != "open":
        return
    bid = mk.get("yes_bid") if t["side"] == "YES" else mk.get("no_bid")
    bid = bid or 0.0
    xf = kfee(bid)
    pnl = (bid - t["entry_price"] - t["entry_fee"] - xf) * t["qty"]
    x("UPDATE trades SET exit_ts=?,exit_price=?,exit_fee=?,exit_reason=?,pnl=?,closed_ts=?,status='exited' WHERE id=?",
      (now, bid, xf, reason, pnl, now, t["id"]))
    W["trade"] = open_trade(mk["ticker"])
    DEMO.on_sell(mk["ticker"], t["side"])
    LIVE.on_sell(mk["ticker"], t["side"])
    W["last_exit_ts"] = now
    W["last_exit_side"] = t["side"]
    add_event(now, mk["ticker"], "PAPER_EXIT", t["side"], S["brti"], W.get("last_p_yes", 0),
              f"PAPER sell {t['qty']} {t['side']} @ {bid * 100:.0f}c, P&L {pnl:+.2f} USD ({reason})")
    write_trades_csv()


def start_window(mk):
    tk = mk["ticker"]
    x("INSERT OR IGNORE INTO windows(ticker,event_ticker,strike,yes_above,open_ts,close_ts) VALUES(?,?,?,?,?,?)",
      (tk, mk["event_ticker"], mk["strike"], 1 if mk["yes_above"] else 0, mk["open"], mk["close"]))
    call = None
    evs = q("SELECT * FROM events WHERE ticker=? AND kind IN ('CALL','EXIT') ORDER BY ts", (tk,))
    if evs and evs[-1]["kind"] == "CALL":
        e = evs[-1]
        call = {"side": e["side"], "p_entry": e["p_yes"] if e["side"] == "YES" else 100 - e["p_yes"], "t": e["ts"]}
    W.clear()
    lm = q("SELECT MAX(ts) m FROM minute_log WHERE ticker=?", (tk,))
    rib = [[r["ts"], r["p_yes"]] for r in q("SELECT ts,p_yes FROM ticks WHERE ticker=? ORDER BY ts", (tk,))]
    adds = q("SELECT MAX(ts) m FROM events WHERE ticker=? AND kind='ADD'", (tk,))
    lx = q("SELECT MAX(exit_ts) m FROM trades WHERE ticker=? AND exit_ts IS NOT NULL", (tk,))
    la = q("SELECT MAX(entry_ts) m FROM trades WHERE ticker=?", (tk,))
    W.update({"ticker": tk, "call": call, "last_veto_key": None, "last_add_ts": adds[0]["m"] if adds and adds[0]["m"] else None, "bucket": int(lm[0]["m"] // CFG["log_every_s"]) if lm and lm[0]["m"] else None,
              "trade": open_trade(tk), "last_p_yes": 50, "ribbon": rib})
    if W.get("last_add_ts") is None:
        W.pop("last_add_ts", None)
    if la and la[0]["m"] and adds and adds[0]["m"] and adds[0]["m"] < la[0]["m"]:
        W.pop("last_add_ts", None)  # the latest ADD belongs to an earlier trade of this window
    W["last_exit_ts"] = lx[0]["m"] if lx and lx[0]["m"] else None
    W["flips"] = {}
    _lx = q("SELECT side FROM trades WHERE ticker=? AND exit_ts IS NOT NULL ORDER BY exit_ts DESC LIMIT 1", (tk,))
    W["last_exit_side"] = _lx[0]["side"] if _lx else None
    for e_ in q("SELECT side, reason FROM events WHERE ticker=? AND kind='FLIP' ORDER BY ts", (tk,)):
        d_ = (e_["reason"] or "").split(" ")[1].rstrip(":") if e_["reason"] else ""
        if ">" in d_ and "bought" in (e_["reason"] or ""):
            W["flips"][d_] = W["flips"].get(d_, 0) + 1
    if W["last_exit_ts"] is None:
        W.pop("last_exit_ts", None)
    log(f"WINDOW {tk} strike {mk['strike']} ({mk['strike_src']}) closes {phx_str(mk['close'])} MST; restored call={call}")


def maybe_add(now, mk, call, M, t, sp):
    """ADD-ON (paper): add 1 contract to the OPEN same-side position when it is winning and P(side)/edge have strengthened.
    trades keeps ONE row per ticker, so qty, entry_price (weighted average) and entry_fee (weighted average per contract) are updated in place;
    the exit / settlement P&L formulas multiply by qty, so they stay correct."""
    if not CFG.get("addon") or t["status"] != "open" or call["side"] != t["side"] or t["qty"] >= CFG["addon_cap"]:
        return
    if now - W.get("last_add_ts", t["entry_ts"]) < CFG["addon_gap_s"]:
        return
    if M["secs_left"] < CFG["addon_min_secs"] or M["p_cross"] > CFG["addon_pc_max"] or M["reversal"] or not M["fresh"]:
        return
    ask = mk.get("yes_ask") if t["side"] == "YES" else mk.get("no_ask")
    bid = mk.get("yes_bid") if t["side"] == "YES" else mk.get("no_bid")
    req = required_edge(ask, bid)
    if req is None or not ask or not (0 < ask < 1):
        return
    ps = M["p_yes"] if t["side"] == "YES" else 100 - M["p_yes"]
    if below_entry_floor(ask):  # floor65: add-ons
        floor_skip(now, mk, t["side"], ask, "add")
        return
    edge = ps - ask * 100
    if ps < CFG["addon_ps"] or edge <= req + CFG["addon_edge_extra"] or bid < t["entry_price"] - 1e-9:
        return  # must be winning (bid >= average entry) and the edge must exceed the entry requirement by addon_edge_extra
    q_, fee = t["qty"], kfee(ask)
    new_px = (t["entry_price"] * q_ + ask) / (q_ + 1)
    new_fee = (t["entry_fee"] * q_ + fee) / (q_ + 1)
    x("UPDATE trades SET qty=?, entry_price=?, entry_fee=? WHERE id=?", (q_ + 1, new_px, new_fee, t["id"]))
    W["trade"] = open_trade(mk["ticker"])
    W["last_add_ts"] = now
    add_event(now, mk["ticker"], "ADD", t["side"], S["brti"], M["p_yes"],
              f"PAPER add 1 {t['side']} @ {ask * 100:.0f}c (fee {fee * 100:.2f}c) -> {q_ + 1} contracts, avg {new_px * 100:.1f}c; "
              f"P({t['side']}) {ps:.0f}%, edge {edge:+.1f} > required {req:.1f} + {CFG['addon_edge_extra']:g}")
    write_trades_csv()
    DEMO.on_buy("ADD", mk["ticker"], t["side"])
    LIVE.on_buy("ADD", mk["ticker"], t["side"])


def projected_side(M):
    """Projected settlement side of the window = the side the model gives more than 50%."""
    return "YES" if M["p_yes"] > 50 else ("NO" if M["p_yes"] < 50 else None)


def flip_signal(M, mk, side):
    """FLIP trigger for a held 'side': raw spot already through the strike AGAINST it AND cross warning >= flip_cw_level against it."""
    CX = M.get("cross") or {}
    sk = CX.get("spot_k")
    if sk is None or CX.get("stale"):
        return None
    wa = (side == "YES") == bool(mk["yes_above"])          # this side wins if the average finishes ABOVE the strike
    spot_against = (sk < 0) if wa else (sk > 0)
    lvl = CX.get("level", 0) or 0
    cw_against = lvl >= CFG.get("flip_cw_level", 2) and CX.get("dir", 0) == (-1 if wa else 1)
    if spot_against and cw_against:
        return {"spot_k": sk, "level": lvl}
    return None


def decide(M, mk, now):
    p_yes, pc, rev = M["p_yes"], M["p_cross"], M["reversal"]
    cmin = CFG["call_min_prob"]
    cand = "YES" if p_yes >= cmin else ("NO" if p_yes <= 100 - cmin else None)
    sp = lambda s: p_yes if s == "YES" else 100 - p_yes
    prev_side = (W.get("call") or {}).get("side")
    exited_this_tick = False
    prev_vkey = W.get("last_veto_key")
    exited = False

    proj = projected_side(M)

    def blocker(s, entry=False):
        if not M["fresh"]:
            return "stale data"
        # EV entries: the cross-risk lock and the reversal warning only block buys AGAINST the projected settlement side
        relaxed = entry and CFG.get("ev_entry", True) and proj == s
        if pc > CFG["cross_lock"] and not relaxed:
            return f"cross risk {pc * 100:.0f}% > {CFG['cross_lock'] * 100:.0f}% - calls locked"
        if rev and not relaxed:
            return "reversal warning (" + M["rev_detail"] + ")"
        if M.get("model_version") == "confirmed":
            for w_ in M.get("warnings") or []:
                if w_["kind"] == "veto" and w_["side"] == s:
                    return f"early warning {w_['key']} ({w_['text']})"
        return None
    call = W.get("call")
    flip_done = False
    t_open = W.get("trade")
    if CFG.get("flip_enabled", True) and t_open and t_open["status"] == "open":
        held = t_open["side"]
        opp = "NO" if held == "YES" else "YES"
        key_d = held + ">" + opp
        fs = flip_signal(M, mk, held)
        if fs and W.setdefault("flips", {}).get(key_d, 0) < CFG.get("flip_max_per_direction", 1) and M["fresh"]:
            why = (f"FLIP {key_d}: spot {fs['spot_k']:+.1f} USD through the strike against {held}, cross warning L{fs['level']} against it")
            add_event(now, mk["ticker"], "EXIT", held, M["brti"], p_yes, why)
            exited = True
            exited_this_tick = True
            paper_exit(now, mk, why)
            W["call"] = call = None
            bought = False
            note = ""
            ask = mk.get("yes_ask") if opp == "YES" else mk.get("no_ask")
            bid = mk.get("yes_bid") if opp == "YES" else mk.get("no_bid")
            req = required_edge(ask, bid)
            if CFG.get("opposite_reentry_cooldown_s", 10):
                note = f"not bought: opposite-entry cooldown ({CFG.get('opposite_reentry_cooldown_s', 10):g}s after the exit)"
            elif M["secs_left"] < CFG.get("flip_min_secs", 20):
                note = f"not bought: {M['secs_left']}s left < {CFG.get('flip_min_secs', 20)}s"
            elif not ask or ask <= 0 or ask >= 1 or req is None:
                note = "not bought: bad contract pricing"
            elif below_entry_floor(ask):  # floor65
                note = f"not bought: {opp} ask {ask * 100:.0f}c < {entry_floor() * 100:.0f}c floor"
                floor_skip(now, mk, opp, ask, "buy")
            else:
                edge = sp(opp) - ask * 100
                if edge <= req:
                    note = f"not bought: EV not positive (edge {edge:+.1f} <= required {req:.1f} at {opp} ask {ask * 100:.0f}c)"
                else:
                    paper_entry(now, mk, opp, sp(opp), ask, edge, flip=key_d)
                    bought = (W.get("trade") or {}).get("status") == "open" and (W.get("trade") or {}).get("side") == opp
                    if bought:
                        W["flips"][key_d] = W["flips"].get(key_d, 0) + 1
                        W["call"] = call = {"side": opp, "p_entry": sp(opp), "t": now}
                        add_event(now, mk["ticker"], "CALL", opp, M["brti"], p_yes,
                                  f"LEAN {opp} (flip): P({opp}) {sp(opp):.0f}%, cross {pc * 100:.0f}%, conf {M['confidence']}")
            add_event(now, mk["ticker"], "FLIP", opp, M["brti"], p_yes,
                      f"FLIP {key_d}: sold {held}; " + (f"bought {opp}" if bought else note))
            flip_done = True
    if call and not flip_done:
        ps, why = sp(call["side"]), None
        if rev:
            why = "reversal warning: " + M["rev_detail"]
        elif ps < CFG["exit_side_below"]:
            why = f"P({call['side']}) {ps:.0f}% < {CFG['exit_side_below']}%"
        elif pc >= CFG["exit_cross"] and ps <= call["p_entry"] - CFG["exit_fade_pts"]:
            why = f"P(cross) {pc * 100:.0f}% >= 60% and P({call['side']}) faded {call['p_entry'] - ps:.0f} pts from entry"
        elif cand and cand != call["side"] and blocker(cand) is None:
            why = f"opposite flip to LEAN {cand}"
        t_open = W.get("trade")
        if why and CFG.get("smart_exit") and t_open and t_open["status"] == "open":
            # SMART EXIT: an exit trigger fired - sell only if a real strike cross against the position is projected, otherwise HOLD.
            CX_ = M.get("cross") or {}
            wa_ = (call["side"] == "YES") == bool(mk["yes_above"])  # this side wins if the 60s average finishes ABOVE the strike
            cw_lvl_ = CX_.get("level", 0) or 0
            cw_against = cw_lvl_ >= CFG["smart_cw_level"] and CX_.get("dir", 0) == (-1 if wa_ else 1)
            if ps < CFG["smart_ps_below"]:
                why += f" | SMART: cross projected (P({call['side']}) {ps:.0f}% < {CFG['smart_ps_below']}%)"
            elif cw_against:
                why += f" | SMART: strike-cross warning level {cw_lvl_} against the position"
            else:
                hk = why.split(" ")[0]
                if W.get("smart_hold_key") != hk or now - W.get("smart_hold_t", 0) >= 30:
                    W["smart_hold_key"], W["smart_hold_t"] = hk, now
                    add_event(now, mk["ticker"], "HOLD", call["side"], M["brti"], p_yes,
                              f"SMART HOLD (no strike cross projected, P({call['side']}) {ps:.0f}% >= {CFG['smart_ps_below']}%, "
                              f"cross warning L{cw_lvl_}): trigger was {why}")
                why = None  # noise: keep the position and the call
        if why:
            # fix830: while paper is flat, log a repeated "reversal warning" EXIT only once per event (same side + reason type)
            _t_open = W.get("trade")
            _flat = not (_t_open and _t_open["status"] == "open")
            _dup = False
            if _flat and why.startswith("reversal warning"):
                _k = (call["side"], why.split(":")[0])
                _dup = W.get("flat_exit_logged") == _k
                W["flat_exit_logged"] = _k
            else:
                W.pop("flat_exit_logged", None)
            if not _dup:
                add_event(now, mk["ticker"], "EXIT", call["side"], M["brti"], p_yes, why)
            exited = True
            exited_this_tick = True
            paper_exit(now, mk, why)
            W["call"] = call = None
    veto = None
    if not call:
        if cand:
            b = blocker(cand, entry=True)
            if b:
                veto = b
            else:
                W["call"] = call = {"side": cand, "p_entry": sp(cand), "t": now}
                add_event(now, mk["ticker"], "CALL", cand, M["brti"], p_yes,
                          f"LEAN {cand}: P({cand}) {sp(cand):.0f}%, cross {pc * 100:.0f}%, conf {M['confidence']}")
        elif CFG.get("ev_entry", True) and proj and M["fresh"] and not (W.get("trade") and W["trade"]["status"] == "open"):
            # EV entry: P is between the LEAN thresholds, but the projected settlement side is priced with positive EV after the
            # normal edge buffer -> take that side (cross-risk lock / reversal warning do not block a buy that agrees with the projection).
            ask_ = mk.get("yes_ask") if proj == "YES" else mk.get("no_ask")
            bid_ = mk.get("yes_bid") if proj == "YES" else mk.get("no_bid")
            req_ = required_edge(ask_, bid_)
            if ask_ and 0 < ask_ < 1 and req_ is not None and sp(proj) - ask_ * 100 > req_:
                W["call"] = call = {"side": proj, "p_entry": sp(proj), "t": now, "ev": True}
                add_event(now, mk["ticker"], "CALL", proj, M["brti"], p_yes,
                          f"EV {proj}: projected settlement {proj}, P({proj}) {sp(proj):.0f}%, edge {sp(proj) - ask_ * 100:+.1f} > required {req_:.1f} at ask {ask_ * 100:.0f}c")
            else:
                veto = f"insufficient evidence (P(YES) {p_yes:.0f}%, need >= {cmin} or <= {100 - cmin})"
        else:
            veto = f"insufficient evidence (P(YES) {p_yes:.0f}%, need >= {cmin} or <= {100 - cmin})"
    if call and not flip_done:
        t = W.get("trade")
        if t and t["status"] == "open":
            maybe_add(now, mk, call, M, t, sp)
        elif t and not CFG.get("reentry", True):
            veto = "one position per market (already traded this window)"
        elif exited_this_tick:
            veto = "re-entry waits: exit happened on this update (no entry in the same tick as an exit)"
        elif W.get("last_exit_ts") and now - W["last_exit_ts"] < CFG.get("reentry_cooldown_s", 5):
            veto = (f"re-entry cooldown ({now - W['last_exit_ts']:.1f}s of {CFG.get('reentry_cooldown_s', 5):g}s after the last exit)")
        elif (CFG.get("opposite_reentry_cooldown_s", 10) and W.get("last_exit_ts") and W.get("last_exit_side")
              and call["side"] != W["last_exit_side"]
              and now - W["last_exit_ts"] < CFG.get("opposite_reentry_cooldown_s", 10)):
            _o = CFG.get("opposite_reentry_cooldown_s", 10)
            veto = (f"opposite-entry cooldown ({now - W['last_exit_ts']:.1f}s of {_o:g}s after the exit of {W['last_exit_side']})")
        else:
            ask = mk.get("yes_ask") if call["side"] == "YES" else mk.get("no_ask")
            bid = mk.get("yes_bid") if call["side"] == "YES" else mk.get("no_bid")
            req = required_edge(ask, bid)
            if not ask or ask <= 0 or ask >= 1:
                veto = "bad contract pricing (no ask on Kalshi)"
            elif req is None:
                veto = f"bad contract pricing (no {call['side']} bid - spread unknown)"
            else:
                edge = sp(call["side"]) - ask * 100
                if edge <= req:
                    veto = (f"bad contract pricing (edge {edge:+.1f} <= required {req:.1f} pts = fee {kfee(ask) * 100:.2f}c"
                            f" + half-spread {(ask - bid) * 50:.1f}c + {CFG['edge_buffer_cents']:.0f}c at {call['side']} ask {ask * 100:.0f}c)")
                elif below_entry_floor(ask):  # floor65: show the skip as the veto reason
                    veto = f"{call['side']} ask {ask * 100:.0f}c < {entry_floor() * 100:.0f}c entry floor"
                    floor_skip(now, mk, call["side"], ask, "buy")
                else:
                    paper_entry(now, mk, call["side"], sp(call["side"]), ask, edge)
    M["veto"] = veto
    M["call"] = f"LEAN {call['side']}" if call else "NO CALL"
    key = re.sub(r"[-+0-9.]+", "#", veto.split("(")[0]).strip() if veto else None
    call_changed = (call["side"] if call else None) != prev_side
    vchanged = False
    if key != prev_vkey:
        # debounce: at 1s recompute a P(YES) sitting on a threshold would flip the veto reason every second;
        # a new veto reason is committed (VETO event + extra log row) once it holds veto_debounce_s, or at once with a call change/EXIT
        pend = W.get("veto_pend")
        if not pend or pend[0] != key:
            pend = W["veto_pend"] = (key, now)
        if call_changed or exited or now - pend[1] >= CFG["veto_debounce_s"]:
            if veto:
                add_event(now, mk["ticker"], "VETO", cand, M["brti"], p_yes, veto)
            W["last_veto_key"] = key
            W.pop("veto_pend", None)
            vchanged = True
    else:
        W.pop("veto_pend", None)
    ch = []
    if exited:
        ch.append("EXIT")
    if call_changed:
        ch.append("call change")
    if vchanged:
        ch.append("veto change")
    M["_changes"] = ch


def cross_post(M, mk, now):
    """Log WARNING / CROSSING onsets (events table + extra log row) and, only when cw_exit_shadow is on, the SHADOW
    EXIT / entry-veto a cross warning against the position or call would have caused (never acts on paper trades)."""
    CX = M.get("cross")
    if not CX:
        return
    lv = CX.get("level", 0)
    prev = W.get("cw_level", 0)
    ch = M.setdefault("_changes", [])
    tk = mk["ticker"]
    arrow = "DOWN" if CX.get("dir", 0) < 0 else "UP"
    t_ = W.get("trade")
    pos = (t_["side"] if t_ and t_["status"] == "open" else None)
    call = (W.get("call") or {}).get("side")
    sk_ = CX.get("spot_k")
    sk_txt = ("%+.1f" % sk_) if sk_ is not None else "n/a"
    eta_txt = ("~%ss (%s)" % (CX["eta_s"], CX["eta_kind"])) if CX.get("eta_s") else "n/a"
    det = ("avg %+.1f vs strike, spot %s; P30 %.0f%% P60 %.0f%% ETA %s; v15 %+.2f/s; signals: %s; call %s%s"
           % (CX["avg_minus_K"], sk_txt, CX["p30"] * 100, CX["p60"] * 100, eta_txt, CX.get("v15") or 0.0,
              ", ".join(CX.get("signals") or []) or "none", M.get("call"), (" pos " + pos) if pos else ""))
    if lv == 2 and prev < 2:
        add_event(now, tk, "XWARN", arrow, M["brti"], M["p_yes"], arrow + " CROSS WARNING: " + det)
        ch.append("xwarn")
    if lv >= 3 and prev < 3:
        add_event(now, tk, "XCROSSING", arrow, M["brti"], M["p_yes"], arrow + " AVERAGE CROSSING STRIKE: " + det)
        ch.append("xcrossing")
    W["cw_peak"] = max(W.get("cw_peak", 0), lv)
    if CX.get("flipped") and W.get("cw_flip_t") != CX.get("t"):
        # cross_post runs on every model cycle (up to 4/s); the flip flag lives for one second, so log it once per cross
        W["cw_flip_t"] = CX.get("t")
        add_event(now, tk, "XCROSSED", "DOWN" if CX.get("crossed_dir", 0) < 0 else "UP", M["brti"], M["p_yes"],
                  "average is now >= %.0f USD on the other side of the strike (%+.1f); warned beforehand: %s (peak level %s)"
                  % (CFG["cw_db_usd"], CX["avg_minus_K"], "yes" if W["cw_peak"] >= 2 else "no", CWN.LEVELS[W["cw_peak"]]))
        ch.append("xcrossed")
        W["cw_peak"] = 0
    W["cw_level"] = lv
    if CFG.get("cw_exit_shadow") and lv >= 2 and CX.get("side"):
        ya = 1 if mk["yes_above"] else 0
        winside = lambda sd: (1 if ya else -1) if sd == "YES" else (-1 if ya else 1)
        if pos and winside(pos) == CX["side"] and not W.get("cw_xexit"):
            bid = mk.get("yes_bid") if pos == "YES" else mk.get("no_bid")
            ent = t_["entry_price"]
            hyp = (bid - ent - (t_.get("entry_fee") or 0) - kfee(bid)) if bid else None
            W["cw_xexit"] = True
            add_event(now, tk, "XEXIT_SHADOW", pos, M["brti"], M["p_yes"],
                      "SHADOW EXIT %s (paper, not executed): cross %s L%d | bid=%s entry=%s hyp_pnl=%s | %s" % (pos, arrow, lv, bid, ent, hyp if hyp is None else round(hyp, 4), det))
        if t_ and t_["status"] == "open" and not W.get("cw_xveto") and abs(now - t_["entry_ts"]) <= 2 and winside(t_["side"]) == CX["side"]:
            W["cw_xveto"] = True
            add_event(now, tk, "XVETO_SHADOW", t_["side"], M["brti"], M["p_yes"],
                      "SHADOW VETO of entry %s (paper, not executed): cross %s L%d was in force at entry | %s" % (t_["side"], arrow, lv, det))
        if call and not W.get("cw_xcall") and winside(call) == CX["side"]:
            W["cw_xcall"] = True
            add_event(now, tk, "XCALL_SHADOW", call, M["brti"], M["p_yes"],
                      "SHADOW: cross %s L%d is against the active LEAN %s (call would be withdrawn) | %s" % (arrow, lv, call, det))


def log_row(M, mk, now):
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
    SH = M.get("shadow") or {}
    cfx = SH.get("cf") or {}
    row.update({
        "d_confirmed": r2((SH.get("inputs") or {}).get("D")), "cf_agree": cfx.get("agree"), "cf_avail": cfx.get("avail"),
        "cf_dir": cfx.get("dir"), "cf_move_usd": cfx.get("move_usd"), "vol_factor": cfx.get("vol_factor"), "cf_label": cfx.get("label"),
        "warnings": "|".join(f"{w_['key']}>{w_['side']}" for w_ in (SH.get("warnings") or [])),
        "p_shadow": r2(((SH.get("alt") or {}).get("p_yes") if M.get("model_version") == "confirmed" else SH.get("p_yes")), 1),
        "shadow_call": SH.get("call"), "shadow_conf": SH.get("conf"), "model_version": M.get("model_version"),
    })
    CXr = M.get("cross") or {}
    row.update({"cw_level": CXr.get("level"), "cw_p30": CXr.get("p30"), "cw_p60": CXr.get("p60"), "cw_eta": CXr.get("eta_s"),
                "cw_dir": CXr.get("dir"), "cw_spot_k": CXr.get("spot_k"), "cw_avg_k": CXr.get("avg_minus_K"),
                "cw_exit_shadow": 1 if CFG.get("cw_exit_shadow") else 0})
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
    try:
        cross_post(M, mk, now)
    except Exception as ex:
        log(f'[crosswarn] post error {ex!r}')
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
        SH = M.get("shadow") or {}
        cfx = SH.get("cf") or {}
        # p_shadow = the model NOT driving P(YES): the confirmed model while model_version=current, the old A-F if confirmed
        p_sh = (SH.get("alt") or {}).get("p_yes") if M.get("model_version") == "confirmed" else SH.get("p_yes")
        x("INSERT INTO ticks(ts,ticker,p_yes,p_cross,brti,secs_left,yes_above,yes_bid,yes_ask,no_bid,no_ask,in_a,in_b,in_c,in_d,in_e,in_f,"
          "p_up,p_lock,model_mode,p_shadow,d_shadow,cf_agree,cf_avail,vol_factor) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
          (now, mk["ticker"], M["p_yes"], M["p_cross"], M["brti"], M["secs_left"], 1 if mk["yes_above"] else 0,
           mk.get("yes_bid"), mk.get("yes_ask"), mk.get("no_bid"), mk.get("no_ask"),
           i["A"], i["B"], i["C"], i["D"], i["E"], i["F"], M["p_up"], M["lock"]["p_lock_yes"], "late" if M["late"] else "full",
           p_sh, (SH.get("inputs") or {}).get("D"), cfx.get("agree"), cfx.get("avail"), cfx.get("vol_factor")))
        SG.tick(now)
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
        SG.arm()  # C-level faulthandler timer: dumps every thread if this cycle does not return within arm_s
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


def settle_window(w, result, price, source):
    now = time.time()
    tk = w["ticker"]
    x("UPDATE windows SET result=?, settle_price=?, settle_source=?, settled_ts=? WHERE ticker=?", (result, price, source, now, tk))
    x("UPDATE minute_log SET result=?, settle_price=? WHERE ticker=?", (result, price, tk))
    for t in q("SELECT * FROM trades WHERE ticker=?", (tk,)):
        if t["status"] == "open":
            pay = 1.0 if t["side"] == result else 0.0
            pnl = (pay - t["entry_price"] - t["entry_fee"]) * t["qty"]
            x("UPDATE trades SET result=?, settle_price=?, pnl=?, closed_ts=?, status='settled' WHERE id=?",
              (result, price, pnl, now, t["id"]))
        else:
            x("UPDATE trades SET result=?, settle_price=? WHERE id=?", (result, price, t["id"]))
    try:
        DEMO.on_settle(tk, result)
        LIVE.on_settle(tk, result)
    except Exception:
        pass
    days = {r["d"] for r in q("SELECT DISTINCT substr(time_phx,1,10) d FROM minute_log WHERE ticker=?", (tk,))}
    for d in days:
        write_day_csv(d)
    write_trades_csv()
    add_event(now, tk, "SETTLE", result, price, 0, f"settled {result} @ {price} ({source})")
    try:
        sc = score_window(tk)
        if sc:
            log(f"SCORED {tk} src={sc['src']} n={sc['n']} brier model {sc['brier_model']:.4f} market {sc['brier_market'] if sc['brier_market'] is not None else 'n/a'}")
        refresh_scorecard()
    except Exception as ex:
        log(f"score error {tk}: {ex!r}")


def settle_once():
    now = time.time()
    for w in q("SELECT * FROM windows WHERE result IS NULL AND close_ts < ?", (now - 3,)):
        try:
            m = kget(f"/markets/{w['ticker']}", 6).get("market") or {}
            res = (m.get("result") or "").lower()
            if res in ("yes", "no"):
                settle_window(w, res.upper(), fnum(m.get("expiration_value")), "Kalshi result")
                continue
        except Exception as e:
            src_set("kalshi_settle", False, repr(e))
        if now - w["close_ts"] > CFG["fallback_settle_after_s"]:
            pts = [p for t, p in hist_since(w["close_ts"] - 60, w["close_ts"]) if t <= w["close_ts"] - 1]
            if pts:
                avg = pts[-1]  # Kalshi's series is already the 60s average; its value at close-1s is the settlement value
                up = avg >= w["strike"]
                res = "YES" if up == bool(w["yes_above"]) else "NO"
                settle_window(w, res, round(avg, 2), "BOSS BRTI 60s-avg fallback (Kalshi result not posted)")
            elif now - w["close_ts"] > 3 * 3600:
                x("UPDATE windows SET result='UNKNOWN', settle_source='no data' WHERE ticker=?", (w["ticker"],))

# ----------------------------------------------------------------------------- scoring / calibration / attribution
INKEYS = ["A", "B", "C", "D", "E", "F"]


def _brier(ps, o):
    return sum((p - o) ** 2 for p in ps) / len(ps) if ps else None


def score_window(tk):
    """Score the logged forecasts for one settled window: Brier (model, market mid at same timestamps) + leave-one-out."""
    w = q("SELECT * FROM windows WHERE ticker=?", (tk,))
    if not w or w[0]["result"] not in ("YES", "NO"):
        return None
    w = w[0]
    o = 1 if w["result"] == "YES" else 0
    ya = 1 if w["yes_above"] else 0
    pts = []
    tk_rows = q("SELECT * FROM ticks WHERE ticker=? AND in_a IS NOT NULL AND secs_left > 0 ORDER BY ts", (tk,))
    if len(tk_rows) >= 10:
        src, last = "ticks(15s)", -1e9
        for r in tk_rows:
            if r["ts"] - last < 15:
                continue
            last = r["ts"]
            mm = (r["yes_bid"] + r["yes_ask"]) / 2 if r["yes_bid"] is not None and r["yes_ask"] is not None else None
            pts.append((r["ts"], r["secs_left"], r["p_yes"] / 100, mm, [r["in_" + k.lower()] for k in INKEYS],
                        r["p_shadow"] / 100 if r.get("p_shadow") is not None else None))
    else:
        src = "minute_log"
        for r in q("SELECT * FROM minute_log WHERE ticker=? AND secs_left > 0 ORDER BY ts", (tk,)):
            mm = (r["yes_bid"] + r["yes_ask"]) / 2 if r["yes_bid"] is not None and r["yes_ask"] is not None else None
            ins = [r["in_a_core"], r["in_b_cross"], r["in_c_flow"], r["in_d_momentum"], r["in_e_regime"], r["in_f_reversal"]]
            pts.append((r["ts"], r["secs_left"], r["p_yes"] / 100, mm, [v or 0.0 for v in ins], None))
    if not pts:
        return None
    pm = [p[2] for p in pts]
    mpts = [p for p in pts if p[3] is not None]
    loo = {}
    for j, k in enumerate(INKEYS):
        pw = []
        for p in pts:
            pu = p[2] * 100 if ya else 100 - p[2] * 100
            pu2 = clamp(pu - (p[4][j] or 0.0), 1, 99)
            pw.append((pu2 if ya else 100 - pu2) / 100)
        loo[k] = _brier(pw, o) - _brier(pm, o)  # >0: input helped (Brier worse without it)
    spts = [p for p in pts if p[5] is not None]
    smk = [p for p in spts if p[3] is not None]
    sc = {"ticker": tk, "close_ts": w["close_ts"], "result": w["result"], "src": src, "n": len(pts), "n_mkt": len(mpts),
          "brier_model": _brier(pm, o), "brier_model_m": _brier([p[2] for p in mpts], o) if mpts else None,
          "brier_market": _brier([p[3] for p in mpts], o) if mpts else None, "loo": json.dumps(loo), "scored_ts": time.time(),
          # shadow: scored on the points where it was logged (needs >= 50% of the window's points)
          "brier_shadow": _brier([p[5] for p in spts], o) if len(spts) >= max(3, len(pts) // 2) else None,
          "n_shadow": len(spts), "brier_model_s": _brier([p[2] for p in spts], o) if len(spts) >= max(3, len(pts) // 2) else None,
          "brier_market_s": _brier([p[3] for p in smk], o) if smk and len(spts) >= max(3, len(pts) // 2) else None}
    SCOLS = ["ticker", "close_ts", "result", "src", "n", "n_mkt", "brier_model", "brier_model_m", "brier_market", "loo", "scored_ts",
             "brier_shadow", "n_shadow", "brier_model_s", "brier_market_s"]
    with DBL:
        DB.execute("DELETE FROM score_points WHERE ticker=?", (tk,))
        DB.executemany("INSERT INTO score_points(ticker,ts,secs_left,p_model,p_market,outcome,yes_above,in_a,in_b,in_c,in_d,in_e,in_f,p_shadow)"
                       " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       [(tk, p[0], p[1], p[2], p[3], o, ya, *p[4], p[5]) for p in pts])
        DB.execute(f"INSERT OR REPLACE INTO scores({','.join(SCOLS)}) VALUES({','.join('?' * len(SCOLS))})", tuple(sc[c] for c in SCOLS))
    return sc


def _calib(rows, key):
    b = [[0, 0.0, 0] for _ in range(10)]
    for r in rows:
        p = r[key]
        if p is None:
            continue
        i = min(9, int(p * 10))
        b[i][0] += 1; b[i][1] += p; b[i][2] += r["outcome"]
    return [{"bucket": f"{i * 10}-{i * 10 + 10}%", "n": n, "avg_p": round(sp / n, 3) if n else None,
             "hit": round(h / n, 3) if n else None} for i, (n, sp, h) in enumerate(b)]


REWEIGHT_FILE = os.path.join(DATADIR, "reweight_proposal.json")


def _p_with(rows, wts):
    out = []
    for r in rows:
        pu = clamp(50 + sum(wts[j] * (r["in_" + k.lower()] or 0.0) for j, k in enumerate(INKEYS)), 1, 99)
        out.append((pu if r["yes_above"] else 100 - pu) / 100)
    return out


def build_reweight(rows_by_win):
    wins = sorted(rows_by_win, key=lambda t: rows_by_win[t][0]["ts"])
    cut = int(len(wins) * 0.7)
    tr = [r for t in wins[:cut] for r in rows_by_win[t]]
    te = [r for t in wins[cut:] for r in rows_by_win[t]]
    obj = lambda rows, w: _brier_o(_p_with(rows, w), rows)
    w = [1.0] * 6
    best = obj(tr, w)
    grid = [g / 10 for g in range(0, 21)]
    for _ in range(3):
        for j in range(6):
            for g in grid:
                cand = w[:]; cand[j] = g
                v = obj(tr, cand)
                if v < best - 1e-9:
                    best, w = v, cand
    mk_te = [r for r in te if r["p_market"] is not None]
    rep_ = {
        "created_phx": phx_str(time.time()), "status": "PROPOSAL ONLY - not applied. Weights stay 1.0 until Zach approves.",
        "method": "coordinate-descent grid (0..2 step 0.1, 3 passes) minimizing Brier of 50+sum(w_k*X_k) on stored A-F contributions;"
                  " time-ordered split: first 70% of windows train, last 30% held-out test",
        "n_windows": len(wins), "train_windows": cut, "test_windows": len(wins) - cut,
        "train_points": len(tr), "test_points": len(te),
        "current_weights": dict(zip(INKEYS, [1.0] * 6)), "proposed_weights": dict(zip(INKEYS, w)),
        "train_brier": {"before": round(obj(tr, [1.0] * 6), 5), "after": round(best, 5)},
        "test_brier": {"before": round(obj(te, [1.0] * 6), 5), "after": round(obj(te, w), 5),
                        "market_mid": round(_brier_o([r["p_market"] for r in mk_te], mk_te), 5) if mk_te else None},
    }
    rep_["test_improves"] = rep_["test_brier"]["after"] < rep_["test_brier"]["before"]
    with open(REWEIGHT_FILE + ".tmp", "w") as f:
        json.dump(rep_, f, indent=1)
    os.replace(REWEIGHT_FILE + ".tmp", REWEIGHT_FILE)
    return rep_


def _brier_o(ps, rows):
    return sum((p - r["outcome"]) ** 2 for p, r in zip(ps, rows)) / len(ps) if ps else None


def refresh_scorecard():
    sc = q("SELECT * FROM scores ORDER BY close_ts")
    n = len(sc)
    out = {"windows_scored": n, "ts": time.time()}
    if n:
        out["brier_model"] = sum(r["brier_model"] for r in sc) / n
        m = [r for r in sc if r["brier_market"] is not None]
        out["windows_with_market"] = len(m)
        if m:
            out["brier_model_matched"] = sum(r["brier_model_m"] for r in m) / len(m)
            out["brier_market"] = sum(r["brier_market"] for r in m) / len(m)
            out["model_wins_windows"] = sum(1 for r in m if r["brier_model_m"] < r["brier_market"])
            out["leader"] = "MODEL" if out["brier_model_matched"] < out["brier_market"] else "MARKET"
        att = {k: 0.0 for k in INKEYS}
        for r in sc:
            for k, v in json.loads(r["loo"] or "{}").items():
                att[k] += v
        out["attribution"] = {k: round(v / n, 5) for k, v in att.items()}
        out["last"] = {k: sc[-1][k] for k in ("ticker", "result", "src", "n", "brier_model", "brier_market")}
        out["last"]["scored_phx"] = phx_str(sc[-1]["scored_ts"])
        pts = q("SELECT * FROM score_points ORDER BY ts")
        out["points"] = len(pts)
        out["calibration_model"] = _calib(pts, "p_model")
        out["calibration_market"] = _calib(pts, "p_market")
        out["sources"] = {s: sum(1 for r in sc if r["src"] == s) for s in {r["src"] for r in sc}}
        ss = [r for r in sc if r.get("brier_shadow") is not None]
        sh = {"windows": len(ss), "label": "SHADOW confirmed-move model (live, not driving P(YES))" if CFG.get("model_version") != "confirmed"
              else "PREVIOUS A-F model (shadow, live)"}
        if ss:
            sh["brier_shadow"] = sum(r["brier_shadow"] for r in ss) / len(ss)
            sh["brier_model_same_pts"] = sum(r["brier_model_s"] for r in ss) / len(ss)
            sm = [r for r in ss if r.get("brier_market_s") is not None]
            sh["brier_market_same_pts"] = sum(r["brier_market_s"] for r in sm) / len(sm) if sm else None
            sh["shadow_beats_model_windows"] = sum(1 for r in ss if r["brier_shadow"] < r["brier_model_s"])
            sh["shadow_beats_market_windows"] = sum(1 for r in sm if r["brier_shadow"] < r["brier_market_s"])
            sh["per_window"] = [{"ticker": r["ticker"], "result": r["result"], "shadow": round(r["brier_shadow"], 4),
                                 "model": round(r["brier_model_s"], 4), "market": r["brier_market_s"] and round(r["brier_market_s"], 4)} for r in ss[-10:]]
            spts = [r for r in pts if r.get("p_shadow") is not None]
            sh["calibration_shadow"] = _calib(spts, "p_shadow")
        out["shadow"] = sh
    prop = None
    try:
        with open(REWEIGHT_FILE) as f:
            prop = json.load(f)
    except Exception:
        pass
    if n >= CFG["reweight_min_windows"] and (not prop or n - prop.get("n_windows", 0) >= CFG["reweight_refresh_every"]):
        by = {}
        for r in q("SELECT * FROM score_points ORDER BY ts"):
            by.setdefault(r["ticker"], []).append(r)
        try:
            prop = build_reweight(by)
            log(f"REWEIGHT proposal written ({prop['n_windows']} windows) -> {REWEIGHT_FILE}")
        except Exception as ex:
            log(f"reweight error {ex!r}")
    try:
        with open(os.path.join(BASE, "research", "confirm", "backtest_result.json")) as f:
            bt_ = json.load(f)
        key_ = "fitted incl. persist (momentum term fitted)"
        tb = bt_["tables"][key_]
        out["shadow_backtest"] = {p_: {v: round(tb[p_][v]["brier"], 4) for v in ("current", "confirmed")} | {"market": round(tb[p_]["current"]["brier_market"], 4)}
                                  for p_ in tb}
        out["shadow_backtest"]["params"] = bt_.get("best_free_persist")
    except Exception:
        pass
    out["reweight_proposal_ready"] = bool(prop) and n >= CFG["reweight_min_windows"]
    out["reweight_needs"] = max(0, CFG["reweight_min_windows"] - n)
    with L:
        S["scorecard"] = out
    return out


def backfill_scores():
    done = {r["ticker"] for r in q("SELECT ticker FROM scores")}
    k = 0
    for w in q("SELECT ticker FROM windows WHERE result IN ('YES','NO') ORDER BY close_ts"):
        if w["ticker"] not in done:
            try:
                if score_window(w["ticker"]):
                    k += 1
            except Exception as ex:
                log(f"backfill score error {w['ticker']}: {ex!r}")
    refresh_scorecard()
    log(f"BACKFILL scored {k} previously settled windows")
    return k

# ----------------------------------------------------------------------------- API
def pnl_stats(now):
    return cached("pnl", 5, lambda: _pnl_stats(now))


def _pnl_stats(now):
    rows = q("SELECT * FROM trades WHERE status IN ('exited','settled')")
    today = phx(now).date()
    allp = sum(r["pnl"] or 0 for r in rows)
    tod = sum(r["pnl"] or 0 for r in rows if r["closed_ts"] and phx(r["closed_ts"]).date() == today)
    wins = sum(1 for r in rows if (r["pnl"] or 0) > 0)
    op = q("SELECT * FROM trades WHERE status='open'")
    return {"pnl_today": round(tod, 2), "pnl_all": round(allp, 2), "wins": wins, "losses": len(rows) - wins,
            "n_trades": len(rows), "open": op}


def fmt_left(s):
    return f"{int(s // 60)}:{int(s % 60):02d}" if s is not None else None


def api_state():
    now = time.time()
    with L:
        M = dict(S["model"] or {})
        mk = dict(S["market"]) if S["market"] else None
        cb, src = S["coinbase"], S["brti_src"]
        brti, bt = S["brti"], S["brti_t"]
        note, srcs = S["market_note"], dict(S["sources"])
    st = pnl_stats(now)
    live = M.get("status") == "LIVE" and mk is not None and now < mk["close"]
    secs = max(0, int(mk["close"] - now)) if live else None
    out = {
        "paper_only": False, "status": "LIVE" if live else "NO MARKET",
        "note": None if live else note,
        "updated_at_phoenix": phx(now).strftime("%b %d, %I:%M:%S %p MST"),
        "model_updated_phoenix": phx(M["ts"]).strftime("%I:%M:%S %p MST") if M.get("ts") else None,
        "ticker": mk["ticker"] if live else None, "strike": mk["strike"] if live else None,
        "strike_source": mk["strike_src"] if live else None,
        "close_time_phoenix": phx(mk["close"]).strftime("%I:%M %p MST") if live else None,
        "brti": r2(brti), "brti_age_s": round(now - bt, 1) if bt else None,
        "distance_to_strike": r2(brti - mk["strike"]) if live and brti else None,
        "seconds_left": secs, "time_left": fmt_left(secs),
        "p_yes": round(M["p_yes"]) if live else None, "p_no": 100 - round(M["p_yes"]) if live else None,
        "p_1m": round(M["p_1m"]) if live else None, "p_2m": round(M["p_2m"]) if live else None,
        "p_5m": round(M["p_5m"]) if live else None, "p_10m": round(M["p_10m"]) if live else None,
        "p_cross": round(M["p_cross"] * 100) if live else None,
        "settle_range": {k: r2(v) for k, v in M["range"].items()} if live else None,
        "call": M.get("call", "NO CALL") if live else "NO MARKET", "confidence": M.get("confidence") if live else None,
        "confidence_reason": M.get("conf_reason") if live else None, "veto": M.get("veto") if live else None,
        "reversal_warning": M.get("reversal") if live else None,
        "kalshi": {k: mk.get(k) for k in ("yes_bid", "yes_ask", "no_bid", "no_ask")} if mk else None,
        "edge_yes_pts": r2(M.get("edge_yes"), 1) if live else None, "edge_no_pts": r2(M.get("edge_no"), 1) if live else None,
        "order_flow": {"side": M["flow"]["side"], "strength": M["flow"]["strength"]} if live else None,
        "inputs_pts": {k: r2(v, 1) for k, v in M["inputs"].items()} if live else None,
        "paper_pnl_today": st["pnl_today"], "paper_pnl_all_time": st["pnl_all"],
        "wins": st["wins"], "losses": st["losses"], "open_paper_position": st["open"][0] if st["open"] else None,
        "data_fresh": bool(M.get("fresh")) if live else (now - bt <= CFG["stale_after_s"] if bt else False),
        "data_source": src, "coinbase_spot": r2(cb), "brti_minus_coinbase": r2(brti - cb) if brti and cb else None,
        "sources": {k: {"ok": v["ok"], "detail": v["detail"], "age_s": round(now - v["t"], 1)} for k, v in srcs.items()},
    }
    LK = M.get("lock") if live else None
    out["brti_note"] = "brti = Kalshi live_data value = rolling 60s simple average of CF BRTI (the settlement statistic)"
    out["raw_brti_est"] = r2(M.get("raw_brti")) if live else None
    out["basis_vs_coinbase"] = r2(M.get("basis")) if live else None
    out["model_mode"] = M.get("model_mode") if live else None
    out["settlement_lock"] = {
        "phase": LK["phase"], "locked_pct": r2(LK["locked_pct"], 1), "observed_partial_avg": r2(LK["obs_avg"]),
        "required_avg_remaining": r2(LK["req_avg"]), "seconds_observed": LK["k"], "seconds_remaining": LK["r"],
        "p_yes_late_window": r2(LK["p_lock_yes"], 1), "projected_settle": r2(LK["mean"]), "settle_sd": r2(LK["sd"]),
        "window_starts_in_s": round(LK["starts_in"]),
    } if LK else None
    out["fees"] = {k: FEE.get(k) for k in ("fee_type", "multiplier", "coef", "formula", "series_source", "coef_source", "cached", "detail", "scheduled_changes")}
    if live and mk:
        out["fees"]["fee_yes_cents"] = r2(kfee(mk.get("yes_ask")) * 100, 2) if mk.get("yes_ask") else None
        out["fees"]["fee_no_cents"] = r2(kfee(mk.get("no_ask")) * 100, 2) if mk.get("no_ask") else None
    out["required_edge_yes_pts"] = r2(M.get("req_yes"), 2) if live else None
    out["required_edge_no_pts"] = r2(M.get("req_no"), 2) if live else None
    out["edge_rule"] = "paper-buy only if edge > fee(ask) + half bid/ask spread + 1c buffer (all in points at the ask being bought)"
    with L:
        sc = dict(S.get("scorecard") or {})
    out["scorecard"] = sc
    out["reweight_proposal_ready"] = bool(sc.get("reweight_proposal_ready"))
    SHd = M.get("shadow") if live else None
    out["model_version"] = CFG.get("model_version", "current")
    if SHd:
        cfx = SHd.get("cf") or {}
        alt = SHd.get("alt")
        out["shadow"] = {"label": "SHADOW (confirmed-move model, not driving P(YES))" if not alt else "PREVIOUS MODEL (current A-F, shadow)",
                         "p_yes": r2(alt["p_yes"] if alt else SHd["p_yes"], 1),
                         "call": None if alt else SHd["call"], "call_reason": None if alt else SHd["call_reason"],
                         "confidence": SHd["conf"], "confidence_reason": SHd["conf_reason"],
                         "inputs_pts": {k: r2(v, 1) for k, v in ((alt or {}).get("inputs") or SHd["inputs"]).items()}}
        out["move_confirmation"] = {k: cfx.get(k) for k in ("label", "dir", "agree", "avail", "conf", "move_usd", "H", "thr_usd", "vol_ratio",
                                                            "vol_factor", "strength", "flow_imb", "burst", "venues", "calc_ms")}
        out["early_warnings"] = SHd.get("warnings")
    out["cross"] = M.get("cross") if live else None
    out["venues"] = {n: {"ok": v["ok"], "trades": v["n"], "last_age_s": round(now - v["last"], 1) if v["last"] else None,
                         "detail": v["detail"], "url": VENUE_WS[n][0]} for n, v in VSTAT.items()}
    out["latency"] = M.get("lat")
    out["volatility"] = M.get("vol") if live else None
    out["quote_source"] = mk.get("quote_src") if mk else None
    out["quote_age_s"] = round(now - mk["quote_t"], 1) if mk and mk.get("quote_t") else None
    out["screener_read"] = screener_summary()
    out["kalshi_rate"] = kalshi_rate_summary()
    with L:
        out["spot_ref"] = {"src": S["raw_src"], "age_s": round(now - S["raw_t"], 2) if S["raw_t"] else None, "ws_msgs": S.get("ws_n", 0),
                           "box_clock_minus_exchange_ms": round(S["clock_skew"] * 1000) if S.get("clock_skew") is not None else None}
    return out


def chart_series(t0):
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
    return out


def api_dash():
    now = time.time()
    st = api_state()
    with L:
        M = S["model"] or {}
        mk = dict(S["market"]) if S["market"] else None
    live = st["status"] == "LIVE"
    d = {"server_now": now, "state": st, "market": None, "pnl": pnl_stats(now)}
    d["min_entry_price"] = CFG.get("min_entry_price")  # floor65 (dashboard tooltip)
    try:
        d["demo"] = DEMO.state()
    except Exception:
        d["demo"] = None
    try:
        d["live"] = LIVE.state()
    except Exception:
        d["live"] = None
    def _last5():
        wins = q("SELECT ticker,close_ts,result,settle_price,last_call,last_p_yes FROM windows WHERE result IN ('YES','NO') ORDER BY close_ts DESC LIMIT 5")
        for w in wins:
            ts_ = window_trades(w["ticker"])
            pn = [t["pnl"] for t in ts_ if t["pnl"] is not None]
            w["trade_pnl"] = r2(sum(pn)) if pn else None
            w["trade_side"] = "/".join(t["side"] for t in ts_) if ts_ else None
            w["n_trades"] = len(ts_)
            w["nitro"] = sum(1 for t in ts_ if t.get("nitro"))  # NITRO label count
            w["close_phx"] = phx(w["close_ts"]).strftime("%I:%M %p")
        return wins
    d["last5"] = cached("last5", 15, _last5)
    swing = hist_since(now - 1800)
    if swing:
        d["swing30"] = {"hi": max(p for _, p in swing), "lo": min(p for _, p in swing),
                        "hi_t": max(swing, key=lambda z: z[1])[0], "lo_t": min(swing, key=lambda z: z[1])[0]}
    if live and mk:
        ser = chart_series(mk["open"] - 5)
        step = max(1, len(ser) // 700)
        ser = ser[::step] + ([ser[-1]] if ser and (len(ser) - 1) % step else [])
        d["market"] = {k: mk[k] for k in ("ticker", "strike", "open", "close", "yes_bid", "yes_ask", "no_bid", "no_ask", "yes_above")}
        d["series"] = [[round(t, 2), round(p, 2)] for t, p in ser]
        d["model"] = {k: M.get(k) for k in ("p_yes", "p_cross", "p_1m", "p_2m", "p_5m", "p_10m", "range", "cone", "points", "inputs", "vol",
                                            "input_detail", "reversal", "rev_detail", "confidence", "conf_reason", "call",
                                            "veto", "edge_yes", "edge_no", "flow", "sigma_1m_bps", "ts", "model_version", "warnings",
                                            "cone_strength")}
        SHd = M.get("shadow") or {}
        if SHd:
            d["model"]["shadow"] = {k: SHd.get(k) for k in ("p_yes", "call", "call_reason", "conf", "conf_base", "conf_adj", "conf_reason",
                                                            "inputs", "detail", "cone_strength", "alt")}
            cfx = dict(SHd.get("cf") or {})
            cfx.pop("vol_parts", None)
            d["model"]["confirm"] = cfx
        d["venues"] = {n: {"ok": v["ok"], "age": round(now - v["last"], 1) if v["last"] else None} for n, v in VSTAT.items()}
        d["cross"] = M.get("cross")
        tk = mk["ticker"]
        d["events"] = cached("ev:" + tk, 30, lambda: q("SELECT ts,kind,side,price,p_yes,reason FROM events WHERE ticker=? ORDER BY ts", (tk,)))
        rib = list(W.get("ribbon") or []) if W.get("ticker") == tk else []
        if not rib:
            rib = cached("rib:" + tk, 5, lambda: [[r["ts"], r["p_yes"]] for r in q("SELECT ts,p_yes FROM ticks WHERE ticker=? ORDER BY ts", (tk,))])
        st_ = max(1, len(rib) // 450)
        d["ribbon"] = rib[::st_] + ([rib[-1]] if rib and (len(rib) - 1) % st_ else [])
    return d


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        b = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        if ctype.startswith("text/html"):
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            try:
                self.send_header("Last-Modified", email.utils.formatdate(os.path.getmtime(os.path.join(WEBDIR, "index.html")), usegmt=True))
            except OSError:
                pass
        else:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _stream(self):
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
            self.wfile.write(b"retry: 1000\n\n")
            self.wfile.flush()
            while True:
                with PUBC:
                    if PUB["ver"] == seen:
                        PUBC.wait(timeout=10)
                    ver, data = PUB["ver"], PUB["data"]
                if ver == seen or not data:
                    self.wfile.write(b": ping\n\n")
                else:
                    seen = ver
                    self.wfile.write(b"data: " + data + b"\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with PUBC:
                S["sse_clients"] = max(0, S.get("sse_clients", 1) - 1)

    def do_GET(self):
        path = self.path.split("?")[0]
        try:
            if path in ("/", "/index.html"):
                with open(os.path.join(WEBDIR, "index.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif path == "/api/state":
                self._send(200, json.dumps(api_state(), default=str, indent=1), "application/json")
            elif path == "/api/dash":
                self._send(200, json.dumps(api_dash(), default=str), "application/json")
            elif path == "/api/stream":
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
            elif path == "/api/health":
                with L:
                    beat = dict(S["beat"])
                self._send(200, json.dumps({"ok": True, "uptime_s": round(time.time() - S["started"]),
                                            "beats_age_s": {k: round(time.time() - v, 1) for k, v in beat.items()},
                                            "latency_60s": lat_summary(60)}), "application/json")
            elif path == "/favicon.ico":
                with open(os.path.join(WEBDIR, "favicon.ico"), "rb") as f:
                    self._send(200, f.read(), "image/x-icon")
            else:
                self._send(404, "not found", "text/plain")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            traceback.print_exc()
            try:
                self._send(500, json.dumps({"error": repr(e)}), "application/json")
            except Exception:
                pass

# ----------------------------------------------------------------------------- main
def loop(name, fn, interval, align=False):
    def run():
        while True:
            t0 = time.time()
            try:
                fn()
            except Exception as e:
                log(f"[{name}] error: {e!r}")
                traceback.print_exc()
            with L:
                S["beat"][name] = time.time()
            if align:
                time.sleep(max(0.2, interval - (time.time() % interval) + 0.05))
            else:
                time.sleep(max(0.05, interval - (time.time() - t0)))
    threading.Thread(target=run, name=name, daemon=True).start()


DEMO = DK.DemoMirror(CFG, os.path.join(DATADIR, "boss.sqlite"), lambda m: log(m))
# Kalshi LIVE mirror (REAL MONEY, Dec 15 2026, Zach: "Connect to my live Kalshi"): same rules as demo, $2/buy, $8/window,
# stop new buys after -$50 realized in a day. Off unless config live_trading is true; /workspace/boss/LIVE.STOP blocks new buys.
LIVE = DK.LiveMirror(CFG, os.path.join(DATADIR, "boss.sqlite"), lambda m: log(m))


def _sg_market_open():
    with L:
        mk = S["market"]
    return bool(mk and mk.get("strike") and time.time() < mk["close"] - 1)


def _sg_recover():
    # In-process feed recovery: re-poll the market list and price on this (fresh) thread, then wake the model loop.
    # Positions, mirrors and exits are untouched; the model loop keeps managing exits as soon as it ticks again.
    for fn in (markets_once, price_once, book_once):
        try:
            fn()
        except Exception as e:
            log(f"stallguard: recover {fn.__name__}: {e!r}")
    MODEL_EV.set()


SG = SGM.StallGuard(os.path.join(BASE, "logs", "stall_dumps.log"), log=lambda m: log(m),
                    soft_s=float(CFG.get("stall_soft_s", 12)), arm_s=float(CFG.get("stall_dump_s", 10)),
                    recover=_sg_recover, market_open=_sg_market_open)


def main():
    srv = ThreadingHTTPServer((CFG["host"], CFG["port"]), H)  # fails fast if port is taken
    srv.daemon_threads = True
    with open(os.path.join(DATADIR, "engine.pid"), "w") as f:
        f.write(str(os.getpid()))
    log(f"BOSS engine starting (paper + Kalshi DEMO mirror + Kalshi LIVE mirror when enabled) on http://{CFG['host']}:{CFG['port']}/  min_edge={CFG['min_edge_pts']} pts"
        f"  model_version={CFG.get('model_version')} (confirmed-move model {'LIVE' if CFG.get('model_version') == 'confirmed' else 'in SHADOW'})")
    try:
        DEMO.start()
    except Exception as e:
        log(f"DEMO mirror start error: {e!r}")
    try:
        LIVE.start()
    except Exception as e:
        log(f"LIVE mirror start error: {type(e).__name__}")
    seed_history()
    for fn in (composite_once, markets_once, book_once, price_once):
        try:
            fn()
        except Exception as e:
            log(f"init {fn.__name__}: {e!r}")
    threading.Thread(target=screener_watch, name="screener_watch", daemon=True).start()
    if CFG["coinbase_ws"]:
        threading.Thread(target=coinbase_ws, name="coinbase_ws", daemon=True).start()
    if CFG.get("venue_ws", True):
        threading.Thread(target=venues_ws, name="venues_ws", daemon=True).start()
    loop("venues", venues_status_once, 5.0)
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
    loop("clock", clock_once, 60)
    threading.Thread(target=model_runner, name="model", daemon=True).start()
    threading.Thread(target=backfill_scores, name="backfill", daemon=True).start()
    threading.Thread(target=srv.serve_forever, name="http", daemon=True).start()
    SG.tick()
    SG.start()
    while True:  # watchdog: exit so run.sh restarts us if the model loop hangs
        time.sleep(15)
        with L:
            b = S["beat"].get("model", S["started"])
        if time.time() - b > 120:
            log("watchdog: model loop stalled >120s, exiting for restart")
            os._exit(3)


if __name__ == "__main__":
    main()
