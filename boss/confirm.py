"""
BOSS confirmed-move logic (SHADOW model, Dec 13 2026). Pure Python, shared by the live engine and the backtest
(research/confirm/backtest.py) so the backtest scores exactly the logic that runs live.

Zach's rule: "Raw spot, only count the move if at least 2 exchanges show it. A jump on light volume gets discounted,
a move with heavier volume behind it counts fully."

Data model: one store per venue = {int second: [last_px, taker_buy_btc, taker_sell_btc, total_btc]}.
taker_buy/sell may be None for venues without a taker side (price-only venues).
PAPER ONLY - this module only does arithmetic on public market data.
"""
import math

DEFAULTS = {
    "cf_horizon_s": 90,          # raw-spot move horizon for D' (tuned on the early windows: 30/60/90)
    "cf_thr_min_usd": 5.0,       # noise threshold floor (USD) a venue's move must exceed to count
    "cf_thr_k": 0.5,             # ... or this many typical H-second moves (sigma * sqrt(H)), whichever is larger
    "cf_min_venues": 2,          # Zach: at least 2 exchanges must show the move
    "cf_px_stale_s": 30,         # a venue's last trade price is usable for this long
    "cf_vol_norm_s": 900,        # volume norm = median same-side taker volume per H over the last 15 min
    "cf_vol_lo": 0.75,           # volume ratio <= lo -> factor = floor (light volume, discounted)
    "cf_vol_hi": 2.0,            # volume ratio >= hi -> factor = 1 (heavier than normal, counts fully)
    "cf_vol_floor": 0.25,        # smallest factor (a light-volume move is discounted, not erased)
    "cf_persist": 0.1,           # momentum persistence used to project the confirmed move forward
    "cf_proj_cap_s": 300,
    "cf_flow_s": 30,             # C': exchange taker-flow window
    "cf_flow_w_ex": 0.0,         # C' = clamp(w_ex * C_exchange + w_old * C_current); both fitted to 0 on the early windows
    "cf_flow_w_old": 0.0,
    "cf_burst_btc": 20.0,        # (d) burst detector: >= 20 BTC Binance spot taker volume on one side in 10 s
    "cf_burst_s": 10,
    "cf_burst_hold_s": 90,       # a burst flag stays active this long
    "cf_gap_usd": 15.0,          # (a) veto a call when raw spot is >= $15 against it vs the 60s average
    "cf_fb_run_usd": 60.0,       # (b) failed breakout: >= $60 range in 120 s ...
    "cf_fb_off_usd": 25.0,       # ... and price >= $25 off the 2-minute high (low) -> confidence cap
    "cf_fb_window_s": 120,
    "cf_scr_bias": 30.0,         # (c) screener bias <= -30 / >= +30 -> veto the opposite call
    "cf_e_weight": 0.0,          # E (regime) weight in the shadow model until it earns it
    "cf_f_needs_spot": True,     # F only counts when its sign agrees with the confirmed raw-spot direction
}


def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def ninv(p):
    p = min(max(p, 1e-9), 1 - 1e-9)
    lo, hi = -12.0, 12.0
    for _ in range(70):
        mid = (lo + hi) / 2
        if ncdf(mid) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


def smoothstep(x):
    x = clamp(x, 0.0, 1.0)
    return x * x * (3 - 2 * x)


def median(v):
    v = sorted(v)
    n = len(v)
    if not n:
        return None
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


def px_at(st, sec, stale):
    """Last trade price at or before 'sec' (forward fill up to 'stale' seconds). Returns (px, age_s)."""
    for s in range(sec, sec - stale - 1, -1):
        a = st.get(s)
        if a is not None:
            return a[0], sec - s
    return None, None


def side_sum(st, s0, s1, j):
    """Sum of column j (1 taker buy, 2 taker sell, 3 total) over seconds (s0, s1]."""
    tot = 0.0
    for s in range(s0 + 1, s1 + 1):
        a = st.get(s)
        if a is not None and a[j] is not None:
            tot += a[j]
    return tot


def has_taker(st, s0, s1):
    for s in range(s1, s0, -1):
        a = st.get(s)
        if a is not None:
            return a[1] is not None
    return False


def _norm(st, now, H, j, P):
    """Median same-side volume per H-second window over the last cf_vol_norm_s (windows ending every 10 s)."""
    W = int(P["cf_vol_norm_s"])
    base = now - W - H
    pre = [0.0]
    for s in range(base + 1, now + 1):
        a = st.get(s)
        pre.append(pre[-1] + (a[j] if (a is not None and a[j] is not None) else 0.0))
    vals = []
    for end in range(now - W, now + 1, 10):
        i1, i0 = end - base, end - H - base
        if i0 >= 0:
            vals.append(pre[i1] - pre[i0])
    return median(vals) or 0.0


def base_sigma(st, now, H, W=900):
    """Typical 1-second USD move of a reference venue over the 15 minutes BEFORE the move window
    (now-W-H .. now-H], so the noise threshold does not inflate during the very move it is judging."""
    last = None
    for s in range(now - W - H - 30, now - W - H + 1):
        a = st.get(s)
        if a is not None:
            last = a[0]
    n = 0
    ss = 0.0
    for s in range(now - W - H + 1, now - H + 1):
        a = st.get(s)
        p = a[0] if a is not None else last
        if p is not None and last is not None:
            d = p - last
            ss += d * d
            n += 1
        last = p
    return math.sqrt(ss / n) if n >= 120 else None


def confirm(stores, now, sig_usd_s, P, H=None):
    """Move confirmation across venues at integer second 'now'.
    sig_usd_s = fallback typical 1-second move in USD; the threshold uses the pre-move baseline of the reference venue.
    Returns a JSON-safe dict."""
    H = int(H or P["cf_horizon_s"])
    stale = int(P["cf_px_stale_s"])
    ref = stores.get("coinbase") or next((s for s in stores.values() if s), {})
    bsig = base_sigma(ref, now, H) if ref else None
    sig_used = bsig if bsig is not None else max(sig_usd_s or 0.0, 0.0)
    thr = max(P["cf_thr_min_usd"], P["cf_thr_k"] * sig_used * math.sqrt(H))
    ven = {}
    for name, st in stores.items():
        if not st:
            continue
        p1, age1 = px_at(st, now, stale)
        p0, _ = px_at(st, now - H, stale)
        if p1 is None or p0 is None:
            ven[name] = {"move": None, "dir": None, "age_s": age1}
            continue
        m = p1 - p0
        ven[name] = {"move": round(m, 2), "dir": (1 if m >= thr else (-1 if m <= -thr else 0)), "age_s": age1, "px": p1}
    moves = [v["move"] for v in ven.values() if v["move"] is not None]
    avail = len(moves)
    up = sum(1 for v in ven.values() if v.get("dir") == 1)
    dn = sum(1 for v in ven.values() if v.get("dir") == -1)
    mn = int(P["cf_min_venues"])
    if up >= mn and up > dn:
        cons, agree = 1, up
    elif dn >= mn and dn > up:
        cons, agree = -1, dn
    else:
        cons, agree = 0, max(up, dn)
    conf = (agree / avail) if (cons and avail) else 0.0
    if cons:
        move = median([v["move"] for v in ven.values() if v.get("dir") == cons])
    else:
        move = median(moves) if moves else 0.0
    # volume behind the move: same-side taker volume over H vs its 15-minute norm (venues with a taker side)
    j = 1 if (cons > 0 or (cons == 0 and (move or 0) >= 0)) else 2
    vsum = nsum = 0.0
    vparts = {}
    warm = []
    for name, st in stores.items():
        if name not in ven or ven[name]["move"] is None or not has_taker(st, now - 60, now):
            continue
        if not any(st.get(s) is not None for s in range(now - int(P["cf_vol_norm_s"]) - H, now - int(P["cf_vol_norm_s"]) + 60)):
            warm.append(name)  # less than ~15 min of trades held for this venue: no fair volume norm yet
            continue
        v = side_sum(st, now - H, now, j)
        nrm = _norm(st, now, H, j, P)
        vparts[name] = [round(v, 3), round(nrm, 3)]
        vsum += v
        nsum += nrm
    if nsum > 0:
        ratio = vsum / nsum
    elif warm and not vparts:
        ratio = 1.0  # warming up (no venue has a 15-min norm yet): treat volume as normal
    else:
        ratio = 1.0 if vsum > 0 else 0.0
    lo, hi, fl = P["cf_vol_lo"], P["cf_vol_hi"], P["cf_vol_floor"]
    vf = fl + (1 - fl) * smoothstep((ratio - lo) / max(1e-9, hi - lo))
    if not cons:
        label = "UNCONFIRMED"
    elif vf >= 0.75:
        label = "CONFIRMED STRONG"
    else:
        label = "CONFIRMED LIGHT"
    strength = conf * vf  # 0..1 combined
    # exchange taker flow (C') over cf_flow_s, all venues with a taker side
    fs = int(P["cf_flow_s"])
    B = S_ = N = 0.0
    for name, st in stores.items():
        if not has_taker(st, now - 60, now):
            continue
        B += side_sum(st, now - fs, now, 1)
        S_ += side_sum(st, now - fs, now, 2)
        if name not in warm:
            N += _norm(st, now, fs, 3, P)
    imb = (B - S_) / (B + S_) if B + S_ > 0 else 0.0
    inten = ((B + S_) / N) if N > 0 else 0.0
    # (d) burst: Binance spot taker volume on one side in cf_burst_s seconds
    bst = stores.get("binance") or {}
    bs = int(P["cf_burst_s"])
    bb, bsl = side_sum(bst, now - bs, now, 1), side_sum(bst, now - bs, now, 2)
    burst = 1 if bb >= P["cf_burst_btc"] and bb > bsl else (-1 if bsl >= P["cf_burst_btc"] and bsl > bb else 0)
    return {"H": H, "thr_usd": round(thr, 2), "base_sig_usd_s": round(sig_used, 3), "venues": ven, "avail": avail, "agree": agree, "up": up, "down": dn,
            "dir": cons, "conf": round(conf, 3), "move_usd": round(move or 0.0, 2), "vol_ratio": round(ratio, 3),
            "vol_factor": round(vf, 3), "vol_parts": vparts, "vol_warming": warm, "label": label, "strength": round(strength, 3),
            "flow_imb": round(imb, 3), "flow_intensity": round(inten, 3), "flow_buy": round(B, 3), "flow_sell": round(S_, 3),
            "burst": burst, "burst_buy10": round(bb, 2), "burst_sell10": round(bsl, 2)}


def failed_breakout(st, now, P):
    """(b) 120 s range >= run and price >= off away from the extreme on the reverse side.
    Returns (-1 failed up-breakout = bearish | +1 failed breakdown = bullish | 0, text)."""
    W = int(P["cf_fb_window_s"])
    pxs, last = [], None
    for s in range(now - W - 30, now + 1):
        a = st.get(s)
        if a is not None:
            last = a[0]
        if last is not None and s >= now - W:
            pxs.append((s, last))
    if len(pxs) < W // 4:
        return 0, None
    hi_s, hi = max(pxs, key=lambda z: z[1])
    lo_s, lo = min(pxs, key=lambda z: z[1])
    cur = pxs[-1][1]
    if hi - lo < P["cf_fb_run_usd"]:
        return 0, None
    if lo_s < hi_s and hi - cur >= P["cf_fb_off_usd"]:
        return -1, "failed breakout: +$%.0f run to %s then -$%.0f off the 2-min high" % (hi - lo, format(hi, ",.0f"), hi - cur)
    if hi_s < lo_s and cur - lo >= P["cf_fb_off_usd"]:
        return 1, "failed breakdown: -$%.0f drop to %s then +$%.0f off the 2-min low" % (hi - lo, format(lo, ",.0f"), cur - lo)
    return 0, None


def shadow_inputs(cf, pA, B, c_old_raw, f_now, e_raw, unc, T, sd, near, P):
    """Shadow (confirmed) inputs in P(UP) points before the late-window blend.
    pA: core P(UP) 0..1. B: crossover points (same as live). c_old_raw: current C before the uncertainty scale.
    f_now: current F (points). sd: settle sd (USD). Returns C', D', E', F' and details."""
    flow_max = P.get("flow_max_pts", 6.0)
    cap = P.get("momentum_cap_pts", 10.0)
    H = cf["H"]
    rate = cf["move_usd"] / H if H else 0.0
    shift = rate * min(T, P["cf_proj_cap_s"]) * P["cf_persist"]
    z = ninv(clamp(pA, 1e-6, 1 - 1e-6))
    d_raw = clamp((ncdf(z + shift / max(sd, 0.01)) - pA) * 100, -cap, cap)
    D = clamp(d_raw * cf["conf"] * cf["vol_factor"], -cap, cap) if cf["dir"] else 0.0
    c_ex = flow_max * clamp(cf["flow_imb"] * min(1.0, cf["flow_intensity"]) * 2.0, -1.0, 1.0)
    if cf["burst"]:
        c_ex = flow_max * cf["burst"]
    Cs = clamp(P["cf_flow_w_ex"] * c_ex + P["cf_flow_w_old"] * c_old_raw, -flow_max, flow_max) * unc
    Es = P["cf_e_weight"] * e_raw * unc
    Fs = f_now
    if P["cf_f_needs_spot"] and f_now:
        if not cf["dir"] or (1 if f_now > 0 else -1) != cf["dir"]:
            Fs = 0.0
    base = pA * 100 + B + Cs + Es + Fs
    if near:  # existing guard: within one typical 1-min move of the strike D alone can't push past 60/40
        D = clamp(D, min(0.0, 40 - base), max(0.0, 60 - base))
    return {"C": Cs, "D": D, "E": Es, "F": Fs, "d_raw": d_raw, "c_ex": c_ex, "shift_usd": shift}


def blend(pA, B, C, D, E, F, T, P):
    """Same final-3-minute rule as the live model: settlement lock drives P, residual w*(B..F) capped at +-3."""
    lw = P.get("late_window_s", 180)
    if T <= lw:
        w = 0.0 if T <= 60 else P.get("late_residual_frac", 0.25) * (T - 60) / (lw - 60)
        tot = (B + C + D + E + F) * w
        mx = P.get("late_residual_max_pts", 3.0)
        capd = clamp(tot, -mx, mx)
        k = (capd / tot) if tot else 0.0
        B, C, D, E, F = ((v * w * k) if tot else 0.0 for v in (B, C, D, E, F))
    p_up = clamp(pA * 100 + B + C + D + E + F, 1, 99)
    return p_up, {"B": B, "C": C, "D": D, "E": E, "F": F}


def warnings(cf, braw, avg60, fb, scr, burst_active, burst_qty, P):
    """Early warnings (shadow). Returns list of {key, side (call it blocks/caps), kind 'veto'|'cap', text}."""
    out = []
    if braw is not None and avg60 is not None:
        g = braw - avg60
        if g <= -P["cf_gap_usd"]:
            out.append({"key": "GAP", "side": "YES", "kind": "veto", "text": "spot $%.0f below 60s avg" % -g})
        elif g >= P["cf_gap_usd"]:
            out.append({"key": "GAP", "side": "NO", "kind": "veto", "text": "spot $%.0f above 60s avg" % g})
    if fb and fb[0]:
        out.append({"key": "FAILED BO" if fb[0] < 0 else "FAILED BD", "side": "YES" if fb[0] < 0 else "NO", "kind": "cap", "text": fb[1]})
    if scr:
        b = scr.get("bias100")
        if b is not None and b <= -P["cf_scr_bias"]:
            out.append({"key": "SCREENER", "side": "YES", "kind": "veto", "text": "screener bias %+.0f" % b})
        elif b is not None and b >= P["cf_scr_bias"]:
            out.append({"key": "SCREENER", "side": "NO", "kind": "veto", "text": "screener bias %+.0f" % b})
        for a in scr.get("flags") or []:
            out.append({"key": "SCR " + ("BEAR" if a["dir"] == "down" else "BULL"), "side": "YES" if a["dir"] == "down" else "NO",
                        "kind": "veto", "text": a["text"]})
    if burst_active:
        out.append({"key": "BURST " + ("SELL" if burst_active < 0 else "BUY"), "side": "YES" if burst_active < 0 else "NO",
                    "kind": "veto", "text": "Binance taker %s %.0f BTC/10s" % ("sell" if burst_active < 0 else "buy", burst_qty or 0)})
    return out
