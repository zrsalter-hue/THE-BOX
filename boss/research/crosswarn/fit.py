#!/usr/bin/env python3
"""BOSS strike-cross warning backtest, stage 2: fit (train = earlier windows) and score (out-of-sample = later windows)."""
import json, math, os, sys, pickle, itertools, statistics, time
sys.path.insert(0, "/workspace/boss")
import crosswarn as CW
from prep import mst, HERE

D = pickle.load(open(os.path.join(HERE, "prep.pkl"), "rb"))
W, CONS, SIG = D["W"], D["cons"], D["sig"]
NTRAIN = int(os.environ.get("NTRAIN", "20"))
TRAIN, TEST = W[:NTRAIN], W[NTRAIN:]
P0 = dict(CW.DEFAULTS)


def cf_of(w, t):
    c = w["cf"].get(t)
    if not c:
        return None, []
    return c, c["wl"]


def side_track(w, P):
    """per-second established side + x (param independent except db)."""
    mem = CW.new_mem()
    out = {}
    for t in w["secs"]:
        x = w["A"][t] - w["K"]
        s, fl = CW.track_side(t, x, P, mem)
        out[t] = (s, x)
    return out


def cores(w, P, stride=1, only_open=False):
    """core() per in-zone second -> {t: c}"""
    st = w.setdefault("_side", side_track(w, P0))
    res = {}
    for i, t in enumerate(w["secs"]):
        if stride > 1 and i % stride:
            continue
        s, x = st[t]
        if s == 0 or abs(x) > P["cw_zone_usd"]:
            continue
        if only_open and s * x <= 0:
            continue
        cf, wl = cf_of(w, t)
        c = CW.core(t, w["K"], w["A"][t], t, CONS, SIG[t], cf, wl, P, s)
        if c:
            res[t] = c
    return res


def labels(w):
    """y30/y60 per second: does a cross event (dir = -side) complete within 30 / 60 s?"""
    ev = w["ev"]
    return ev


def logloss(wins, P, stride=3):
    tot = n = 0
    for w in wins:
        st = w.setdefault("_side", side_track(w, P0))
        cs = cores(w, P, stride, only_open=True)
        evt = [(a, d) for a, d, _ in w["ev"]]
        for t, c in cs.items():
            s, x = st[t]
            y30 = any(t < a <= t + 30 and d == -s for a, d in evt)
            y60 = any(t < a <= t + 60 and d == -s for a, d in evt)
            for p, y in ((c["p30"], y30), (c["p60"], y60)):
                p = min(max(p, 1e-3), 1 - 1e-3)
                tot += -(math.log(p) if y else math.log(1 - p))
            n += 2
    return tot / max(1, n), n


def fit_params():
    grid = {"cw_lam": [0.0, 0.25, 0.5, 0.8], "cw_ka": [0.0, 1.0], "cw_kc": [0.0, 1.0, 2.0], "cw_sig_k": [0.7, 1.0, 1.5],
            "cw_b_warn": [0.0, 0.7], "cw_b_conf": [0.0, 0.7]}
    keys = list(grid)
    res = []
    t0 = time.time()
    for vals in itertools.product(*[grid[k] for k in keys]):
        P = dict(P0, **dict(zip(keys, vals)))
        ll, n = logloss(TRAIN, P)
        res.append((ll, dict(zip(keys, vals))))
    res.sort(key=lambda z: z[0])
    print("fit params (logloss on train, 30s+60s labels):", round(time.time() - t0, 1), "s")
    base = logloss(TRAIN, dict(P0, cw_lam=0.0, cw_kc=0.0, cw_ka=0.0, cw_b_warn=0.0, cw_b_conf=0.0, cw_sig_k=1.0))[0]
    print(" no-drift baseline", round(base, 4))
    for ll, p in res[:6]:
        print(" ", round(ll, 4), p)
    return res[0][1], res


# ---------------------------------------------------------------------------------- level simulation + metrics
def levels(w, cs, P):
    mem = CW.new_mem()
    L, SD = {}, {}
    for t in w["secs"]:
        x = w["A"][t] - w["K"]
        s, fl = CW.track_side(t, x, P, mem)
        if s == 0 or abs(x) > P["cw_zone_usd"]:
            mem["level"], mem["low_since"] = 0, None
            L[t], SD[t] = 0, s
            continue
        c = cs.get(t)
        L[t] = CW.update_level(t, x, s, c, P, mem)
        SD[t] = s
    return L, SD


def lead_of(L, secs_set, tc, k, op):
    if L.get(tc - 1, 0) < k:
        return None
    u = tc - 1
    while u - 1 >= op and L.get(u - 1, 0) >= k:
        u -= 1
    return tc - u


def runs(L, SD, w, k):
    out, a = [], None
    secs = w["secs"]
    for t in secs + [secs[-1] + 1]:
        on = t <= secs[-1] and L.get(t, 0) >= k and not (L.get(t, 0) == 3 and w["A"].get(t) is not None and SD[t] * (w["A"][t] - w["K"]) <= 0)
        if on and a is None:
            a = t
        if not on and a is not None:
            out.append((a, t - 1, SD[a]))
            a = None
    return out


def flip_lead(series, tc, d, thr=50.0):
    """lead of the series' first flip across 50 toward the new side (d=+1 -> value rises above 50)."""
    pts = [(t, v) for t, v in series if v is not None and tc - 240 <= t <= tc + 120]
    onnew = lambda v: (v > thr) if d == 1 else (v < thr)
    prev = None
    flips = []
    for t, v in pts:
        cur = onnew(v)
        if prev is not None and cur and not prev:
            flips.append(t)
        prev = cur
    if not pts:
        return None
    # state at tc: was the series already on the new side at tc?
    before = [v for t, v in pts if t <= tc]
    if before and onnew(before[-1]):
        pre = [f for f in flips if f <= tc]
        if pre:
            return tc - pre[-1]
        return tc - pts[0][0]       # already on the new side for the whole lookback (>= this long)
    post = [f for f in flips if f > tc]
    return tc - post[0] if post else None   # negative = flipped after the cross


def evaluate(wins, cs_by, P, kind="ev", ks=(1, 2)):
    res = {}
    hours = sum((w["close"] - w["open"]) for w in wins) / 3600.0
    for k in ks:
        leads, miss, hit = [], 0, 0
        fa = ep = 0
        for w in wins:
            L, SD = levels(w, cs_by[w["ticker"]], P)
            w.setdefault("_lv", {})[(id(P), k)] = (L, SD)
            for tc, d, te in w[kind]:
                ld = lead_of(L, None, tc, k, w["open"])
                if ld is None:
                    miss += 1
                else:
                    hit += 1
                    leads.append(ld)
            for a, b, s in runs(L, SD, w, k):
                ep += 1
                ok = any(a <= tc <= b + 90 and d == -s for tc, d, te in w[kind])
                if not ok:
                    fa += 1
        res[k] = {"events": hit + miss, "hit": hit, "miss": miss, "leads": leads, "episodes": ep, "false_alarms": fa, "hours": hours,
                  "fa_per_hr": fa / hours if hours else 0}
    return res


def summarize(r):
    l = r["leads"]
    return "hit %d/%d  lead med %s min %s max %s  | episodes %d, false %d (%.1f/hr)" % (
        r["hit"], r["events"], ("%.0f" % statistics.median(l)) if l else "-", min(l) if l else "-", max(l) if l else "-",
        r["episodes"], r["false_alarms"], r["fa_per_hr"])


def fit_thresholds(P, cs_train):
    best = {}
    for k, (names, grid) in {1: (("cw_watch_p30", "cw_watch_p60"), (itertools.product([0.05, 0.1, 0.2, 0.3], [0.15, 0.25, 0.35, 0.5]))),
                             2: (("cw_warn_p30", "cw_warn_p60"), (itertools.product([0.3, 0.4, 0.5, 0.65, 0.8], [0.5, 0.6, 0.7, 0.8, 0.9])))}.items():
        cost_fa = 5.0 if k == 1 else 15.0
        rows = []
        for vals in grid:
            Q = dict(P, **dict(zip(names, vals)))
            if k == 2 and Q["cw_warn_p30"] < Q["cw_watch_p30"]:
                continue
            r = evaluate(TRAIN, cs_train, Q, ks=(k,))[k]
            J = sum(min(l, 90) for l in r["leads"]) - 60.0 * r["miss"] - cost_fa * r["false_alarms"]
            rows.append((J, vals, r))
        rows.sort(key=lambda z: -z[0])
        print("thresholds level", k, "top:")
        for J, v, r in rows[:4]:
            print("   J=%.0f %s %s" % (J, v, summarize(r)))
        best[k] = dict(zip(names, rows[0][1]))
        P = dict(P, **best[k])
        if k == 1:
            Pw = P
    return P


if __name__ == "__main__":
    t0 = time.time()
    Pbest, allres = fit_params()
    P = dict(P0, **Pbest)
    cs_all = {w["ticker"]: cores(w, P) for w in W}
    print("cores", round(time.time() - t0, 1))
    P = fit_thresholds(P, cs_all)
    json.dump({k: v for k, v in P.items()}, open(os.path.join(HERE, "cw_params.json"), "w"), indent=1)
    print("PARAMS", json.dumps({k: P[k] for k in P if k != "cw_exit_shadow"}))
    for name, wins in (("TRAIN (in-sample)", TRAIN), ("TEST (out-of-sample)", TEST)):
        for kind in ("ev", "ev_spot"):
            r = evaluate(wins, cs_all, P, kind=kind)
            print(name, "avg-cross" if kind == "ev" else "spot-cross", "| WATCH:", summarize(r[1]), "\n   |  WARNING:", summarize(r[2]))
    pickle.dump({"P": P, "cs": cs_all}, open(os.path.join(HERE, "fit.pkl"), "wb"))
    print("done", round(time.time() - t0, 1))
