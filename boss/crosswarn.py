"""
BOSS STRIKE-CROSS WARNING (Dec 13 2026). Pure Python, shared by the live engine and the backtest
(research/crosswarn/backtest_cross.py) so the backtest scores exactly the logic that runs live.

Zach: "Boss should not be allowing the price to cross strike ever with the absolute soonest warning of it."

What is warned about: Kalshi's published value (the rolling 60 s average of BRTI that settles KXBTC15M) crossing the
strike. That average is a trailing mean, so it lags raw spot by ~30 s (+~2 s publication lag). Given the raw spot path we
already know most of what the average will do for the next 30 s; the warning projects the average forward from
(1) the known spot path, (2) spot velocity / acceleration, (3) the confirmed multi-exchange move (confirm.py), and puts a
Gaussian uncertainty around it (sigma from BOSS's 1 s EWMA). Early warnings (burst, gap, failed breakout, screener) that
point toward the strike add to the logit. Output: P(avg crosses within 30 s / 60 s), ETA, and the levels
NONE / WATCH / WARNING / CROSSING with hysteresis. PAPER ONLY - arithmetic on public market data.
"""
import math

LEVELS = ["NONE", "WATCH", "WARNING", "CROSSING"]

DEFAULTS = {
    "cw_db_usd": 5.0,          # side is "established" once the average is >= $5 from the strike (also the cross-event rule)
    "cw_lag_s": 2,             # publication lag of the 60 s average vs exchange time (measured: best fit 1-3 s)
    "cw_vel_s": 15,            # velocity window (s)
    "cw_lam": 0.0,             # share of the current spot velocity assumed to persist
    "cw_ka": 0.0,              # acceleration term (velocity change over the last 30 s) added to the velocity
    "cw_kc": 0.0,              # confirmed-move boost: kc * strength * move/H added to the projected velocity
    "cw_drift_cap_s": 30,      # projected drift stops growing after this many seconds
    "cw_vcap": 0.6,            # |projected velocity| <= vcap * sigma (USD per sqrt-s) per second
    "cw_sig_k": 0.7,           # multiplier on the 1 s EWMA sigma
    "cw_e0": 2.0,              # USD noise floor (measured: official avg vs Coinbase-mean reconstruction sd ~ $2.2)
    "cw_b_warn": 0.0,          # logit added per early warning pointing toward the strike
    "cw_b_conf": 0.0,          # logit added x confirmed strength (toward) / subtracted (away)
    "cw_watch_p60": 0.55, "cw_watch_p30": 0.03,
    "cw_warn_p30": 0.2, "cw_warn_p60": 0.95,
    "cw_exit_frac": 0.5,      # hysteresis: thresholds x this must be lost before a level is released
    "cw_hold_s": 12,            # ... for this many consecutive seconds
    "cw_cross_eta_s": 4,       # CROSSING when the projected average touches the strike within this many seconds
    "cw_zone_usd": 150.0,      # no projection when the average is farther than this from the strike
    "cw_exit_shadow": False,   # SHADOW paper EXIT/veto on a warning against the open position / call (never acts)
}


def _slope(xs):
    n = len(xs)
    if n < 3:
        return 0.0
    mx = (n - 1) / 2.0
    my = sum(xs) / n
    sxx = sum((i - mx) ** 2 for i in range(n))
    return sum((i - mx) * (v - my) for i, v in enumerate(xs)) / sxx if sxx else 0.0


def new_mem():
    return {"side": 0, "level": 0, "low_since": None, "last_same": None, "crossed_t": None, "crossed_dir": 0, "onset": {}}


def track_side(t, x, P, mem):
    """Established side (+1 = average above the strike) with a $cw_db deadband; returns (side, flipped).
    A CROSS EVENT = the average has gone >= db beyond the strike on the other side; its time is the last second it was
    still on the old side (+1 s) i.e. the real zero crossing."""
    db = P["cw_db_usd"]
    side = mem["side"]
    flipped = False
    if side == 0:
        if abs(x) >= db:
            side = mem["side"] = 1 if x > 0 else -1
            mem["last_same"] = t
    else:
        if side * x > 0:
            mem["last_same"] = t
        if side * x <= -db:
            mem["crossed_t"] = (mem["last_same"] or t) + 1
            mem["crossed_dir"] = -side
            side = mem["side"] = -side
            mem["last_same"] = t
            mem["level"], mem["low_since"] = 0, None
            flipped = True
    return side, flipped


def core(t, K, a_off, ta, sp, sig_s, cf, wl, P, side):
    """Threshold-free part: P(cross within 30/60 s), ETA, projected averages. Returns dict or None."""
    lag = int(P["cw_lag_s"])
    n0 = t - 130
    try:
        arr = [sp[s] for s in range(n0, t + 1)]
    except KeyError:
        return None
    pre = [0.0]
    for v in arr:
        pre.append(pre[-1] + v)
    ix = lambda s: s - n0
    s0 = arr[-1]
    V = int(P["cw_vel_s"])
    v15 = _slope(arr[-V:])
    v_old = _slope(arr[-2 * V:-V])
    acc = v15 - v_old
    veff = P["cw_lam"] * (v15 + P["cw_ka"] * acc)
    if cf and cf.get("dir"):
        veff += P["cw_kc"] * cf["dir"] * cf.get("strength", 0.0) * abs(cf.get("move_usd", 0.0)) / max(1, cf.get("H", 90))
    vcap = P["cw_vcap"] * sig_s
    veff = max(-vcap, min(vcap, veff))
    cap = int(P["cw_drift_cap_s"])
    ea = min(ta - lag, t)
    if ea - 59 < n0:
        return None
    corr = a_off - (pre[ix(ea) + 1] - pre[ix(ea - 59)]) / 60.0
    sk = P["cw_sig_k"] * sig_s
    e0sq = P["cw_e0"] ** 2
    eta, eta_kind = None, None
    p30 = p60 = 0.0
    A30 = A60 = None
    Fm = 0.0
    for tau in range(1, 61):
        e = t + tau - lag
        if e <= t:
            m = (pre[ix(e) + 1] - pre[ix(e - 59)]) / 60.0
        else:
            m_f = e - t
            Fm += min(m_f, cap) if True else 0
            known = pre[ix(t) + 1] - pre[ix(e - 59)]
            m = (known + m_f * s0 + veff * Fm) / 60.0
        aexp = m + corr
        d = side * (aexp - K)
        te = tau - lag if tau > lag else 0
        sd = math.sqrt(e0sq + (sk ** 2) * (te ** 3) / 3.0 / 3600.0)
        p = math.erfc(d / (sd * 1.41421356)) if d > 0 else 1.0
        if p > 1.0:
            p = 1.0
        if tau == 30:
            A30 = aexp
        if tau == 60:
            A60 = aexp
        if d <= 0 and eta is None:
            eta, eta_kind = tau, "path"
        if eta is None and p >= 0.5:
            eta, eta_kind = tau, "prob"
        if tau <= 30 and p > p30:
            p30 = p
        if p > p60:
            p60 = p
    ntow = naway = 0
    seen = set()
    for w in wl or []:
        if w["key"] in seen:
            continue
        seen.add(w["key"])
        wdir = -1 if w["side"] == "YES" else 1
        if wdir == -side:
            ntow += 1
        else:
            naway += 1
    adj = P["cw_b_warn"] * (ntow - 0.5 * naway)
    if cf and cf.get("dir"):
        adj += P["cw_b_conf"] * cf.get("strength", 0.0) * (1 if cf["dir"] == -side else -1)
    if adj:
        def lg(p, a):
            p = min(max(p, 1e-4), 1 - 1e-4)
            z = math.log(p / (1 - p)) + a
            return 1 / (1 + math.exp(-z))
        p30, p60 = lg(p30, adj), lg(p60, adj)
    if p60 < p30:
        p60 = p30
    return {"p30": p30, "p60": p60, "eta": eta, "eta_kind": eta_kind, "spot": s0, "corr": corr, "v15": v15, "acc": acc,
            "v_eff": veff, "a30": A30, "a60": A60, "n_toward": ntow, "n_away": naway, "adj": adj,
            "spot_minus_avg": s0 + corr - a_off, "spot_across": side * (s0 + corr - K) <= 0}


def update_level(t, x, side, c, P, mem):
    """Levels NONE/WATCH/WARNING/CROSSING with hysteresis. c = core() dict (or None)."""
    p30, p60 = (c["p30"], c["p60"]) if c else (0.0, 0.0)
    eta, ek = (c["eta"], c["eta_kind"]) if c else (None, None)
    def lvl(f):
        if side * x <= 0 or (ek == "path" and eta is not None and eta <= P["cw_cross_eta_s"]):
            return 3
        if p30 >= P["cw_warn_p30"] * f or p60 >= P["cw_warn_p60"] * f:
            return 2
        if p30 >= P["cw_watch_p30"] * f or p60 >= P["cw_watch_p60"] * f:
            return 1
        return 0
    cand = lvl(1.0)
    cur = mem["level"]
    if cand >= cur:
        cur, mem["low_since"] = cand, None
    else:
        if lvl(P["cw_exit_frac"]) >= cur:
            mem["low_since"] = None
        elif mem["low_since"] is None:
            mem["low_since"] = t
        elif t - mem["low_since"] >= P["cw_hold_s"]:
            cur, mem["low_since"] = max(cand, cur - 1), t
    mem["level"] = cur
    return cur


def assess(t, K, a_off, ta, sp, sig_s, cf, wl, P, mem):
    """One call per second. t int second (exchange time); K strike; a_off latest official 60 s average (published at
    second ta); sp contiguous per-second consensus spot dict; sig_s USD per sqrt(s); cf confirm.py result or None;
    wl early-warning list; mem hysteresis memory (mutated). Returns a JSON-safe dict."""
    x = a_off - K
    side, flipped = track_side(t, x, P, mem)
    out = {"t": t, "K": K, "side": side, "a_off": round(a_off, 2), "avg_minus_K": round(x, 2), "level": 0, "name": "NONE",
           "flipped": flipped, "p30": 0.0, "p60": 0.0, "eta_s": None, "eta_kind": None, "dir": 0,
           "crossed_ago_s": (t - mem["crossed_t"]) if mem.get("crossed_t") else None, "crossed_dir": mem.get("crossed_dir", 0)}
    if side == 0 or abs(x) > P["cw_zone_usd"]:
        mem["level"], mem["low_since"] = 0, None
        return out
    out["dir"] = -side
    c = core(t, K, a_off, ta, sp, sig_s, cf, wl, P, side)
    lv = update_level(t, x, side, c, P, mem)
    out["level"], out["name"] = lv, LEVELS[lv]
    if c:
        out.update({"p30": round(c["p30"], 4), "p60": round(c["p60"], 4), "eta_s": c["eta"], "eta_kind": c["eta_kind"],
                    "spot": round(c["spot"], 2), "spot_minus_avg": round(c["spot_minus_avg"], 2), "v15": round(c["v15"], 3),
                    "acc": round(c["acc"], 3), "v_eff": round(c["v_eff"], 3), "a30": round(c["a30"], 2) if c["a30"] is not None else None,
                    "a60": round(c["a60"], 2) if c["a60"] is not None else None, "n_toward": c["n_toward"], "n_away": c["n_away"],
                    "adj": round(c["adj"], 2), "corr": round(c["corr"], 2), "spot_across": c["spot_across"]})
    return out


class ConsState:
    """Multi-exchange consensus raw spot, one value per second (shared by the engine and the backtest).
    cons(sec) = median over venues with a fresh trade of (venue price - venue's 10-min mean offset vs Coinbase); a single
    venue (or none) falls back to Coinbase. Venue offsets are measured against Coinbase so a venue with a persistent premium
    (USDT pairs) does not look like a move."""

    def __init__(self, px_at, venues, stale=30, off_s=600):
        self.px_at, self.venues, self.stale, self.off_s = px_at, list(venues), stale, off_s
        self.cons = {}
        self.diff = {v: {} for v in venues}
        self.dsum = {v: 0.0 for v in venues}
        self.dn = {v: 0 for v in venues}
        self.last = None
        self.n_used = 0

    def step(self, stores, sec):
        cb = self.px_at(stores["coinbase"], sec, self.stale)[0] if stores.get("coinbase") else None
        vals = {}
        for v in self.venues:
            st = stores.get(v)
            if not st:
                continue
            p = self.px_at(st, sec, self.stale)[0]
            if p is None:
                continue
            vals[v] = p
            if cb is not None and v != "coinbase":
                d = self.diff[v]
                d[sec] = p - cb
                self.dsum[v] += p - cb
                self.dn[v] += 1
                old = d.pop(sec - self.off_s, None)
                if old is not None:
                    self.dsum[v] -= old
                    self.dn[v] -= 1
        adj = []
        for v, p in vals.items():
            off = (self.dsum[v] / self.dn[v]) if (v != "coinbase" and self.dn[v] > 20) else 0.0
            adj.append(p - off)
        self.n_used = len(adj)
        if adj:
            adj.sort()
            n = len(adj)
            c = adj[n // 2] if n % 2 else 0.5 * (adj[n // 2 - 1] + adj[n // 2])
            self.last = c
        elif self.last is None:
            return None
        self.cons[sec] = self.last
        if len(self.cons) > 400:
            for k in [k for k in self.cons if k < sec - 300]:
                del self.cons[k]
        return self.last
