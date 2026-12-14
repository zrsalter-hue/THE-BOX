#!/usr/bin/env python3
"""Stage 3: thresholds/hysteresis fit on TRAIN, scoring on TRAIN and TEST, lead-time comparison vs the current model's P(YES)
and Kalshi's mid, false alarms (strict = no >=$5 cross within 90 s; touch-adjusted = no zero crossing at all), 7:50 PM window detail."""
import json, math, os, sys, pickle, itertools, statistics, time
sys.path.insert(0, "/workspace/boss")
import crosswarn as CW
import fit as F
from fit import W, TRAIN, TEST, mst, levels, lead_of, runs, flip_lead, HERE

FD = pickle.load(open(os.path.join(HERE, "fit.pkl"), "rb"))
P, CS = FD["P"], FD["cs"]


def touches(w):
    out, prev = [], 0
    for t in w["secs"]:
        x = w["A"][t] - w["K"]
        s = 1 if x > 0 else (-1 if x < 0 else 0)
        if s and prev and s != prev:
            out.append((t, s))
        if s:
            prev = s
    return out


for w in W:
    w["touch"] = touches(w)
    w["ticks"] = [(t, v, (m * 100 if (m is not None and m <= 1.0) else m)) for t, v, m in w["ticks"]]


def evaluate(wins, Pq, k, kind="ev", lv=None):
    leads, miss, hit, ep, fa_strict, fa_adj = [], 0, 0, 0, 0, 0
    per = []
    hours = sum((w["close"] - w["open"]) for w in wins) / 3600.0
    for w in wins:
        L, SD = levels(w, CS[w["ticker"]], Pq)
        for tc, d, te in w[kind]:
            ld = lead_of(L, None, tc, k, w["open"])
            per.append((w["ticker"], tc, d, ld))
            if ld is None:
                miss += 1
            else:
                hit += 1
                leads.append(ld)
        for a, b, s in runs(L, SD, w, k):
            ep += 1
            if not any(a <= tc <= b + 90 and d == -s for tc, d, te in w["ev"]):
                fa_strict += 1
                if not any(a <= tc <= b + 90 and d == -s for tc, d in w["touch"]):
                    fa_adj += 1
    return {"events": hit + miss, "hit": hit, "miss": miss, "leads": leads, "episodes": ep, "fa_strict": fa_strict, "fa_adj": fa_adj,
            "hours": hours, "per": per}


def summ(r):
    l = r["leads"]
    med = ("%.0f" % statistics.median(l)) if l else "-"
    return "hit %d/%d  lead s: median %s min %s max %s | alarm episodes %d: false(strict) %d = %.1f/hr, false(no touch either) %d = %.1f/hr" % (
        r["hit"], r["events"], med, min(l) if l else "-", max(l) if l else "-", r["episodes"], r["fa_strict"], r["fa_strict"] / r["hours"],
        r["fa_adj"], r["fa_adj"] / r["hours"])


if __name__ == "__main__":
    t0 = time.time()
    best = {}
    Pq = dict(P)
    rows = []
    for hold, ef in itertools.product([6, 12], [0.75, 0.5]):
        for w30, w60 in itertools.product([0.2, 0.3, 0.5, 0.7, 0.85], [0.4, 0.5, 0.65, 0.8, 0.95]):
            Q = dict(Pq, cw_hold_s=hold, cw_exit_frac=ef, cw_warn_p30=w30, cw_warn_p60=w60)
            r = evaluate(TRAIN, Q, 2)
            J = sum(min(l, 60) for l in r["leads"]) - 60 * r["miss"] - 40 * r["fa_adj"] - 10 * (r["fa_strict"] - r["fa_adj"])
            rows.append((J, hold, ef, w30, w60, r))
    rows.sort(key=lambda z: -z[0])
    print("WARNING level search (train): J = sum(min(lead,60)) - 60/miss - 40/false(no touch) - 10/touch-only")
    for J, h, ef, a, b, r in rows[:6]:
        print("  J=%.0f hold %s exit %s p30>=%s p60>=%s | %s" % (J, h, ef, a, b, summ(r)))
    J, hold, ef, w30, w60, _ = rows[0]
    Pq.update(cw_hold_s=hold, cw_exit_frac=ef, cw_warn_p30=w30, cw_warn_p60=w60)
    rows2 = []
    for a, b in itertools.product([0.03, 0.05, 0.1, 0.2], [0.1, 0.2, 0.3, 0.4, 0.55]):
        if a > w30 or b > w60:
            continue
        Q = dict(Pq, cw_watch_p30=a, cw_watch_p60=b)
        r = evaluate(TRAIN, Q, 1)
        J = sum(min(l, 90) for l in r["leads"]) - 60 * r["miss"] - 10 * r["fa_adj"] - 3 * (r["fa_strict"] - r["fa_adj"])
        rows2.append((J, a, b, r))
    rows2.sort(key=lambda z: -z[0])
    print("WATCH level search (train): J = sum(min(lead,90)) - 60/miss - 10/false(no touch) - 3/touch-only")
    for J, a, b, r in rows2[:4]:
        print("  J=%.0f p30>=%s p60>=%s | %s" % (J, a, b, summ(r)))
    Pq.update(cw_watch_p30=rows2[0][1], cw_watch_p60=rows2[0][2])
    json.dump(Pq, open(os.path.join(HERE, "cw_params.json"), "w"), indent=1)
    print("FINAL PARAMS", json.dumps(Pq))
    res = {}
    for name, wins in (("TRAIN (in-sample)", TRAIN), ("TEST (out-of-sample)", TEST), ("ALL", W)):
        for kind, kn in (("ev", "avg crosses"), ("ev_spot", "spot crosses")):
            for k, ln in ((1, "WATCH"), (2, "WARNING")):
                r = evaluate(wins, Pq, k, kind)
                res[(name, kn, ln)] = r
                print("%-22s %-13s %-8s %s" % (name, kn, ln, summ(r)))
    # ------- lead comparison vs the current model's P(YES) flip and Kalshi mid flip (avg crosses)
    print("\nPER AVG-CROSS lead times (s before the average crossed the strike; negative = after)")
    print("%-26s %-8s %-4s | %-7s %-7s | %-9s %-9s | split" % ("window", "cross", "dir", "WATCH", "WARNING", "P(YES)>50", "Kalshi>50"))
    cmp_rows = []
    ntr = {w["ticker"] for w in TRAIN}
    for w in W:
        Lw1 = Lw2 = None
        L, SD = levels(w, CS[w["ticker"]], Pq)
        for tc, d, te in w["ev"]:
            # P(YES): series is YES prob; the new side: for yes_above windows an up-cross lifts YES above 50
            up = d if w["yes_above"] else -d
            py = flip_lead([(t, v) for t, v, m in w["ticks"]], tc, up)
            km = flip_lead([(t, m) for t, v, m in w["ticks"]], tc, up)
            l1, l2 = lead_of(L, None, tc, 1, w["open"]), lead_of(L, None, tc, 2, w["open"])
            cmp_rows.append((w["ticker"], tc, d, l1, l2, py, km, "train" if w["ticker"] in ntr else "test"))
            f = lambda v: "-" if v is None else str(v)
            print("%-26s %-8s %-4s | %-7s %-7s | %-9s %-9s | %s" % (w["ticker"], mst(tc), "UP" if d > 0 else "DOWN", f(l1), f(l2), f(py), f(km), cmp_rows[-1][-1]))
    for sp in ("train", "test", "all"):
        rr = [r for r in cmp_rows if sp == "all" or r[-1] == sp]
        def med(i):
            v = [r[i] for r in rr if r[i] is not None]
            return ("%.0f" % statistics.median(v)) if v else "-"
        print("MEDIAN lead [%s, n=%d]: WATCH %s WARNING %s | P(YES) flip %s | Kalshi flip %s  (P(YES) flip found %d, Kalshi %d)" % (
            sp, len(rr), med(3), med(4), med(5), med(6), sum(1 for r in rr if r[5] is not None), sum(1 for r in rr if r[6] is not None)))
    # ------- 7:45-8:00 PM MST window detail
    tk = "KXBTC15M-26DEC132200-00"
    w = next(w for w in W if w["ticker"] == tk)
    L, SD = levels(w, CS[tk], Pq)
    cs = CS[tk]
    print("\n7:45-8:00 PM window", tk, "K=", w["K"], "avg crosses:", [(mst(a), "UP" if d > 0 else "DOWN") for a, d, _ in w["ev"]], "touches:", [(mst(a), s) for a, s in w["touch"]])
    ticks = w["ticks"]
    def near(series, t):
        best = None
        for tt, v, m in series:
            if tt <= t:
                best = (v, m)
        return best
    for tc, d, te in w["ev"]:
        print(" -- cross %s %s (established %s)" % (mst(tc), "UP" if d > 0 else "DOWN", mst(te)))
        print("   time      avg-K   spot-K  p30   p60   ETA  level      P(YES)  KalshiMid")
        for t in range(tc - 80, tc + 11, 4):
            c = cs.get(t)
            x = w["A"].get(t, 0) - w["K"]
            sp = (c["spot"] + c["corr"] - w["K"]) if c else None
            pm = near(ticks, t)
            lvn = CW.LEVELS[L.get(t, 0)]
            print("   %s %+7.1f %s %s %s %s %-9s %s %s" % (mst(t), x, ("%+7.1f" % sp) if sp is not None else "   -   ",
                  ("%.2f" % c["p30"]) if c else " -  ", ("%.2f" % c["p60"]) if c else " -  ",
                  ("%3s" % c["eta"]) if c and c["eta"] else "  -", lvn, ("%5.0f" % pm[0]) if pm and pm[0] is not None else "  -  ",
                  ("%5.1f" % pm[1]) if pm and pm[1] is not None else "  -  "))
    pickle.dump({"cmp": cmp_rows, "P": Pq}, open(os.path.join(HERE, "fit2.pkl"), "wb"))
    print("done", round(time.time() - t0, 1))
