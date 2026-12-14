#!/usr/bin/env python3
"""BOSS confirmed-move SHADOW model backtest (paper research only; read-only on BOSS's DB).
Current model = BOSS's own logged P(YES) (ticks at >=15 s spacing, or minute_log for the earliest windows) - exactly what
the scorecard scores. Confirmed model = same core A and crossover B, E weight 0, F only when the confirmed raw-spot
direction agrees, D' = confirmed raw-spot move (confirm.py) x confirmation x volume factor, C' = current C + exchange
taker flow. Exchange history: research/confirm/hist/*.json (fetch_hist.py). Time split: fit on the earlier windows,
test on the later ones."""
import json, math, os, sqlite3, sys, itertools, datetime, time
sys.path.insert(0, "/workspace/boss")
import confirm as CF

HERE = os.path.dirname(os.path.abspath(__file__))
SKEW = 3.15  # box clock minus exchange time (s); BOSS rows carry box-clock ts
CFG = dict(CF.DEFAULTS)
CFG.update({"flow_max_pts": 6.0, "momentum_cap_pts": 10.0, "late_window_s": 180, "late_residual_frac": 0.25,
            "late_residual_max_pts": 3.0})
VEN = ["coinbase", "binance", "kraken", "bitstamp", "okx"]


def mst(t):
    return datetime.datetime.fromtimestamp(t - 7 * 3600, datetime.UTC).strftime("%H:%M:%S")


def load_stores():
    st = {}
    for v in VEN:
        d = json.load(open(os.path.join(HERE, "hist", v + ".json")))
        st[v] = {int(k): a for k, a in d.items()}
    return st


STORES = load_stores()
CB = STORES["coinbase"]


def cb_px(sec, stale=30):
    return CF.px_at(CB, sec, stale)[0]


_sig = {}


def sigma_usd_s(sec):
    """EWMA (half-life 15 s) of the last 60 one-second Coinbase log moves -> USD per sqrt-second; floor 1.5 bps/min."""
    if sec in _sig:
        return _sig[sec]
    lam = 0.5 ** (1 / 15.0)
    num = den = 0.0
    prev = cb_px(sec - 60)
    for s in range(sec - 59, sec + 1):
        p = cb_px(s)
        if p and prev:
            r = math.log(p / prev)
            w = lam ** (sec - s)
            num += w * r * r
            den += w
        prev = p
    px = cb_px(sec) or 47000
    s1m = math.sqrt(num / den * 60) if den else 0.0004
    s1m = max(s1m, 1.5e-4)
    v = s1m * px / math.sqrt(60)
    _sig[sec] = v
    return v


def load_points():
    db = sqlite3.connect("file:/workspace/boss/data/boss.sqlite?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    wins = [dict(r) for r in db.execute("SELECT * FROM windows WHERE result IN ('YES','NO') ORDER BY close_ts")]
    out = []
    for w in wins:
        tk = w["ticker"]
        rows = [dict(r) for r in db.execute("SELECT * FROM ticks WHERE ticker=? AND in_a IS NOT NULL AND secs_left>0 ORDER BY ts", (tk,))]
        pts = []
        if len(rows) >= 10:
            src, last = "ticks", -1e9
            for r in rows:
                if r["ts"] - last < 15:
                    continue
                last = r["ts"]
                pts.append({"ts": r["ts"], "p_yes": r["p_yes"], "pc": r["p_cross"], "brti": r["brti"], "p_lock": r["p_lock"],
                            "yb": r["yes_bid"], "ya": r["yes_ask"], "A": r["in_a"], "B": r["in_b"], "C": r["in_c"], "D": r["in_d"],
                            "E": r["in_e"], "F": r["in_f"]})
        else:
            src = "minute_log"
            for r in db.execute("SELECT * FROM minute_log WHERE ticker=? AND secs_left>0 ORDER BY ts", (tk,)):
                r = dict(r)
                pts.append({"ts": r["ts"], "p_yes": r["p_yes"], "pc": (r["p_cross"] or 0) / 100, "brti": r["brti"],
                            "p_lock": r.get("p_lock"), "yb": r["yes_bid"], "ya": r["yes_ask"], "A": r["in_a_core"] or 0,
                            "B": r["in_b_cross"] or 0, "C": r["in_c_flow"] or 0, "D": r["in_d_momentum"] or 0,
                            "E": r["in_e_regime"] or 0, "F": r["in_f_reversal"] or 0})
        if not pts:
            continue
        o = 1 if w["result"] == "YES" else 0
        for p in pts:
            p.update(ticker=tk, close=w["close_ts"], K=w["strike"], ya_up=w["yes_above"], o=o, src=src)
        out.append({"ticker": tk, "close": w["close_ts"], "result": w["result"], "K": w["strike"], "pts": pts, "src": src})
    return out


def prep(p):
    """Reconstruct the raw (pre-blend) inputs the live model had at this point."""
    tt = p["ts"] - SKEW
    sec = int(tt)
    T = max(0.0, p["close"] - tt)
    ya = 1 if p["ya_up"] else 0
    if p["p_lock"] is not None:
        pA = (p["p_lock"] if ya else 100 - p["p_lock"]) / 100
    else:
        pA = 0.5 + (p["A"] or 0) / 100
    pA = CF.clamp(pA, 1e-6, 1 - 1e-6)
    A = (pA - 0.5) * 100
    unc = 4 * pA * (1 - pA)
    B = -A * 0.15 * (p["pc"] or 0)
    w = 1.0
    if T <= 180:
        w = 0.0 if T <= 60 else 0.25 * (T - 60) / 120
    def raw(v, scale):
        if w <= 0:
            return 0.0
        return (v or 0.0) / w / scale if scale > 0.02 else 0.0
    c_old_raw = raw(p["C"], unc)
    e_raw = raw(p["E"], unc)
    f_now = raw(p["F"], 1.0)
    sig = sigma_usd_s(sec)
    tau = max(0.0, T - 60)
    sd = math.sqrt(sig ** 2 * tau + sig ** 2 * 20.5 + 1.0)
    # raw spot estimate: Coinbase + basis (basis = 60s avg - mean Coinbase over the previous 60 s)
    cbs = [cb_px(s) for s in range(sec - 59, sec + 1)]
    cbs = [c for c in cbs if c]
    cbn = cb_px(sec)
    braw = (cbn + (p["brti"] - sum(cbs) / len(cbs))) if (cbn and cbs and p["brti"]) else p["brti"]
    near = abs(braw - p["K"]) <= sig * math.sqrt(60)
    p.update(tt=tt, sec=sec, T=T, pA=pA, A=A, unc=unc, Braw=B, c_old_raw=c_old_raw, e_raw=e_raw, f_now=f_now, sig=sig, sd=sd,
             braw=braw, near=near, mid=((p["yb"] + p["ya"]) / 2) if (p["yb"] is not None and p["ya"] is not None) else None)
    return p


_cf_cache = {}


def cf_at(p, H, thr_k):
    key = (p["sec"], H, thr_k)
    c = _cf_cache.get(key)
    if c is None:
        P = dict(CFG, cf_thr_k=thr_k)
        c = CF.confirm(STORES, p["sec"], p["sig"], P, H=H)
        _cf_cache[key] = c
    return c


def vf_of(ratio, lo, hi, fl):
    return fl + (1 - fl) * CF.smoothstep((ratio - lo) / max(1e-9, hi - lo))


def model_p(p, prm, variant="confirmed"):
    """P(YES) 0..1 for one point under a variant."""
    ya = 1 if p["ya_up"] else 0
    if variant == "current":
        return p["p_yes"] / 100
    P = dict(CFG, **prm)
    cf = dict(cf_at(p, P["cf_horizon_s"], P["cf_thr_k"]))
    cf["vol_factor"] = vf_of(cf["vol_ratio"], P["cf_vol_lo"], P["cf_vol_hi"], P["cf_vol_floor"])
    # current inputs (raw) for the partial variants
    D_cur_raw = 0.0
    if p["T"] > 180:
        D_cur_raw = p["D"] or 0.0
    sh = CF.shadow_inputs(cf, p["pA"], p["Braw"], p["c_old_raw"], p["f_now"], p["e_raw"], p["unc"], p["T"], p["sd"], p["near"], P)
    Ccur = p["c_old_raw"] * p["unc"]
    if variant == "noE":
        C, D, E, F = Ccur, D_cur_raw, 0.0, p["f_now"]
    elif variant == "noE_F":
        C, D, E, F = Ccur, D_cur_raw, 0.0, sh["F"]
    elif variant == "noE_F_D":
        C, D, E, F = Ccur, sh["D"], 0.0, sh["F"]
    else:
        C, D, E, F = sh["C"], sh["D"], sh["E"], sh["F"]
    if variant in ("noE", "noE_F") and p["T"] <= 180:
        D = 0.0  # stored late D is already blended; drop (w small, capped)
    p_up, eff = CF.blend(p["pA"], p["Braw"], C, D, E, F, p["T"], P)
    p["_last"] = (cf, sh, eff)
    return (p_up if ya else 100 - p_up) / 100


def brier(ps, os_):
    return sum((a - b) ** 2 for a, b in zip(ps, os_)) / len(ps) if ps else None


def score(wins, prm, variant):
    per = []
    allp, allo = [], []
    for w in wins:
        ps = [model_p(p, prm, variant) for p in w["pts"]]
        os_ = [p["o"] for p in w["pts"]]
        mk = [(p["mid"], p["o"]) for p in w["pts"] if p["mid"] is not None]
        mm = [(model_p(p, prm, variant), p["o"]) for p in w["pts"] if p["mid"] is not None]
        per.append({"ticker": w["ticker"], "b": brier(ps, os_), "b_m": brier([a for a, _ in mm], [b for _, b in mm]) if mm else None,
                    "b_mkt": brier([a for a, _ in mk], [b for _, b in mk]) if mk else None, "n": len(ps)})
        allp += ps
        allo += os_
    n = len(per)
    m = [r for r in per if r["b_mkt"] is not None]
    return {"windows": n, "points": len(allp), "brier": sum(r["b"] for r in per) / n if n else None,
            "brier_matched": sum(r["b_m"] for r in m) / len(m) if m else None,
            "brier_market": sum(r["b_mkt"] for r in m) / len(m) if m else None,
            "won_vs_market": sum(1 for r in m if r["b_m"] < r["b_mkt"]), "n_market": len(m),
            "brier_pooled": brier(allp, allo), "per": per, "_p": allp, "_o": allo}


def calib(ps, os_):
    b = [[0, 0.0, 0] for _ in range(10)]
    for p, o in zip(ps, os_):
        i = min(9, int(p * 10))
        b[i][0] += 1; b[i][1] += p; b[i][2] += o
    return [(f"{i*10}-{i*10+10}%", n, round(sp / n, 3) if n else None, round(h / n, 3) if n else None) for i, (n, sp, h) in enumerate(b)]


def main():
    t0 = time.time()
    wins = load_points()
    for w in wins:
        for p in w["pts"]:
            prep(p)
    n = len(wins)
    cut = int(sys.argv[1]) if len(sys.argv) > 1 else int(round(n * 0.6))
    train, test = wins[:cut], wins[cut:]
    print(f"{n} settled windows with logged forecasts; train = first {cut} ({mst(train[0]['close'])}..{mst(train[-1]['close'])} MST close),"
          f" test = last {len(test)} ({mst(test[0]['close'])}..{mst(test[-1]['close'])} MST close)")
    # ---- grid on TRAIN only
    grid = {"cf_horizon_s": [30, 60, 90], "cf_thr_k": [0.5, 1.0], "cf_persist": [0.25],
            "cf_vol_floor": [0.25, 0.5], "cf_flow_w_ex": [0.0, 0.5, 1.0], "cf_flow_w_old": [0.0, 0.5, 1.0]}
    def fit(g):
        keys = list(g)
        res = []
        for vals in itertools.product(*[g[k] for k in keys]):
            prm = dict(zip(keys, vals))
            res.append((score(train, prm, "confirmed")["brier"], prm))
        res.sort(key=lambda z: z[0])
        return res
    res = fit(grid)
    best = res[0][1]
    res0 = fit(dict(grid, cf_persist=[0.0, 0.1, 0.25, 0.5]))
    best_free = res0[0][1]
    prior = {k: CF.DEFAULTS[k] for k in grid}
    print(f"grid A (persist held at BOSS's existing 0.25): {len(res)} combos on TRAIN; best train Brier {res[0][0]:.4f} with {best}")
    print("top 5:", [(round(b, 4), p) for b, p in res[:5]])
    print(f"grid B (persist also fitted): best train Brier {res0[0][0]:.4f} with {best_free}")
    out = {"split": {"n": n, "train": [w["ticker"] for w in train], "test": [w["ticker"] for w in test]}, "best": best,
           "best_free_persist": best_free, "prior": prior}
    tables = {}
    for name, prm in (("fitted", best), ("fitted incl. persist (momentum term fitted)", best_free), ("prior (pre-set defaults)", prior)):
        tables[name] = {}
        for part, ws in (("train (in-sample)", train), ("test (out-of-sample)", test), ("all", wins)):
            row = {}
            for v in ("current", "noE", "noE_F", "noE_F_D", "confirmed"):
                s = score(ws, prm, v)
                row[v] = s
            tables[name][part] = row
    out["tables"] = {nm: {pt: {v: {k: s[k] for k in ("windows", "points", "brier", "brier_matched", "brier_market", "won_vs_market", "n_market", "brier_pooled")}
                               for v, s in row.items()} for pt, row in t.items()} for nm, t in tables.items()}
    for nm, t in tables.items():
        print(f"\n=== {nm} params ===")
        print(f"{'set':22s} {'variant':12s} {'win':>3s} {'pts':>5s} {'Brier(win-avg)':>14s} {'matched':>8s} {'market':>8s} {'won/mkt':>8s} {'pooled':>7s}")
        for pt, row in t.items():
            for v, s in row.items():
                print(f"{pt:22s} {v:12s} {s['windows']:3d} {s['points']:5d} {s['brier']:14.4f} {s['brier_matched'] or 0:8.4f} {s['brier_market'] or 0:8.4f} {s['won_vs_market']:3d}/{s['n_market']:<4d} {s['brier_pooled']:7.4f}")
    # head to head per test window (fitted)
    hc = tables["fitted incl. persist (momentum term fitted)"]["test (out-of-sample)"]
    print("\nper-window TEST (fitted): ticker  current  confirmed  market")
    h2h = []
    for a, b in zip(hc["current"]["per"], hc["confirmed"]["per"]):
        h2h.append((a["ticker"], round(a["b"], 4), round(b["b"], 4), a["b_mkt"] and round(a["b_mkt"], 4)))
        print("  ", *h2h[-1])
    out["test_per_window"] = h2h
    out["confirmed_beats_current_test_windows"] = sum(1 for _, c, s, _ in h2h if s < c)
    # calibration (test)
    out["calibration_test"] = {"current": calib(hc["current"]["_p"], hc["current"]["_o"]), "confirmed": calib(hc["confirmed"]["_p"], hc["confirmed"]["_o"])}
    mk = [(p["mid"], p["o"]) for w in test for p in w["pts"] if p["mid"] is not None]
    out["calibration_test"]["market"] = calib([a for a, _ in mk], [b for _, b in mk])
    print("\ncalibration TEST bucket: n/avg/hit  current | confirmed | market")
    for i in range(10):
        c, s, m = out["calibration_test"]["current"][i], out["calibration_test"]["confirmed"][i], out["calibration_test"]["market"][i]
        print(f"  {c[0]:8s} {c[1]:4d} {c[2]} {c[3]} | {s[1]:4d} {s[2]} {s[3]} | {m[1]:4d} {m[2]} {m[3]}")
    # ---- drop window second by second (true MST 19:52:00 - 19:54:30), fitted params
    db = sqlite3.connect("file:/workspace/boss/data/boss.sqlite?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    tk = "KXBTC15M-26DEC132200-00"
    w = [x for x in wins if x["ticker"] == tk][0]
    rows = [dict(r) for r in db.execute("SELECT * FROM ticks WHERE ticker=? ORDER BY ts", (tk,))]
    T0 = 1797217200 - 8 * 60   # 19:52:00 MST true
    T1 = T0 + 150
    drop = []
    best = best_free
    P = dict(CFG, **best)
    for r in rows:
        tt = r["ts"] - SKEW
        if not (T0 <= tt <= T1):
            continue
        p = {"ts": r["ts"], "p_yes": r["p_yes"], "pc": r["p_cross"], "brti": r["brti"], "p_lock": r["p_lock"], "yb": r["yes_bid"],
             "ya": r["yes_ask"], "A": r["in_a"], "B": r["in_b"], "C": r["in_c"], "D": r["in_d"], "E": r["in_e"], "F": r["in_f"],
             "ticker": tk, "close": w["close"], "K": w["K"], "ya_up": 1, "o": 0}
        prep(p)
        ps = model_p(p, best, "confirmed")
        cf, sh, eff = p["_last"]
        fb = CF.failed_breakout(CB, p["sec"], P)
        # burst active if a >=20 BTC 10s burst happened within cf_burst_hold_s
        bact, bq = 0, 0.0
        for s in range(p["sec"] - int(P["cf_burst_hold_s"]), p["sec"] + 1, 2):
            bs_ = CF.side_sum(STORES["binance"], s - 10, s, 2)
            bb_ = CF.side_sum(STORES["binance"], s - 10, s, 1)
            if bs_ >= P["cf_burst_btc"] and bs_ > bb_:
                bact, bq = -1, max(bq, bs_)
            elif bb_ >= P["cf_burst_btc"] and bb_ > bs_ and bact == 0:
                bact, bq = 1, max(bq, bb_)
        wl = CF.warnings(cf, p["braw"], p["brti"], fb, None, bact, bq, P)
        drop.append({"t": mst(tt), "cb": cb_px(p["sec"]), "raw": round(p["braw"], 1), "avg60": round(p["brti"], 1), "K": w["K"],
                     "cur": r["p_yes"], "conf": round(ps * 100, 1), "mkt": round(p["mid"] * 100, 1) if p["mid"] else None,
                     "D": round(r["in_d"] or 0, 1), "E": round(r["in_e"] or 0, 1), "F": round(r["in_f"] or 0, 1),
                     "Dp": round(eff["D"], 1), "Fp": round(eff["F"], 1), "Cp": round(eff["C"], 1), "C": round(r["in_c"] or 0, 1),
                     "agree": f"{cf['agree']}/{cf['avail']}", "dir": cf["dir"], "move": cf["move_usd"], "vf": round(cf["vol_factor"], 2),
                     "label": cf["label"], "warn": ",".join(x["key"] for x in wl)})
    print("\nDROP WINDOW", tk, "(true MST; fitted params)")
    print(" time      coinbase  rawest  avg60   | cur  conf  kalshi | D    E    F    C   | D'   F'   C'   | agree dir  move   vf  label             warnings")
    last = None
    for d in drop:
        sec = int(d["t"][-2:])
        if last is not None and sec % 5 != 0:
            continue
        print(f" {d['t']}  {d['cb'] or 0:9.2f} {d['raw']:8.1f} {d['avg60']:8.1f} | {d['cur']:4.0f} {d['conf']:5.1f} {d['mkt'] or 0:5.1f} | {d['D']:4.1f} {d['E']:4.1f} {d['F']:4.1f} {d['C']:4.1f} | {d['Dp']:4.1f} {d['Fp']:4.1f} {d['Cp']:4.1f} | {d['agree']:5s} {d['dir']:+d} {d['move']:6.1f} {d['vf']:4.2f} {d['label']:17s} {d['warn']}")
        last = sec
    out["drop"] = drop
    seg = [d for d in drop if "19:52:30" <= d["t"] <= "19:54:30"]
    if seg:
        out["drop_mean_19_52_30_to_19_54_30"] = {k: round(sum(d[k] for d in seg if d[k] is not None) / len(seg), 1) for k in ("cur", "conf", "mkt")}
        print("mean 19:52:30-19:54:30:", out["drop_mean_19_52_30_to_19_54_30"])
    json.dump(out, open(os.path.join(HERE, "backtest_result.json"), "w"), indent=1, default=str)
    print(f"done in {time.time() - t0:.0f}s -> backtest_result.json")


if __name__ == "__main__":
    main()
