#!/usr/bin/env python3
"""BOSS strike-cross warning backtest, stage 1: per-second precompute (paper research only; read-only on BOSS's DB).
Builds, for every logged window, the per-second series: official 60 s average A (Kalshi live_data), consensus raw spot,
sigma, confirm.py result (only near the strike), early warnings, and the cross events."""
import json, math, os, sqlite3, sys, pickle, time, datetime
sys.path.insert(0, "/workspace/boss")
import confirm as CF
import crosswarn as CW

HERE = os.path.dirname(os.path.abspath(__file__))
HIST = os.path.join(HERE, "..", "confirm", "hist")
SKEW = 3.15
VEN = ["coinbase", "binance", "kraken", "bitstamp", "okx"]
P_CF = dict(CF.DEFAULTS)
P_CW = dict(CW.DEFAULTS)


def mst(t):
    return datetime.datetime.fromtimestamp(t - 7 * 3600, datetime.UTC).strftime("%H:%M:%S")


def load():
    stores = {}
    for v in VEN:
        stores[v] = {int(k): a for k, a in json.load(open(os.path.join(HIST, v + ".json"))).items()}
    ld = json.load(open(os.path.join(HERE, "ld.json")))
    A = {int(k): v for k, v in ld["A"].items()}
    db = sqlite3.connect("file:/workspace/boss/data/boss.sqlite?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    wins = [dict(r) for r in db.execute("SELECT * FROM windows WHERE result IN ('YES','NO') ORDER BY close_ts")]
    return stores, A, wins, db


def sigma_series(cb, lo, hi):
    """USD per sqrt-second: EWMA (half-life 15 s) of 1 s Coinbase log moves over 60 s, floor 1.5 bps/min (BOSS's own rule)."""
    lam = 0.5 ** (1 / 15.0)
    px = {}
    last = None
    for s in range(lo - 70, hi + 1):
        a = cb.get(s)
        if a is not None:
            last = a[0]
        px[s] = last
    out = {}
    for sec in range(lo, hi + 1):
        num = den = 0.0
        prev = px[sec - 60]
        for s in range(sec - 59, sec + 1):
            p = px[s]
            if p and prev:
                r = math.log(p / prev)
                w = lam ** (sec - s)
                num += w * r * r
                den += w
            prev = p
        s1m = max(math.sqrt(num / den * 60) if den else 0.0004, 1.5e-4)
        out[sec] = s1m * (px[sec] or 47000) / math.sqrt(60)
    return out


def cross_events(xs, ts, db):
    """xs = list of (t, avg_minus_K). Returns events [(t_cross, dir, t_established)]. dir=+1 up-cross."""
    side, last_same, ev = 0, None, []
    for t, x in xs:
        if side == 0:
            if abs(x) >= db:
                side, last_same = (1 if x > 0 else -1), t
        else:
            if side * x > 0:
                last_same = t
            if side * x <= -db:
                ev.append((last_same + 1, -side, t))
                side, last_same = -side, t
    return ev


def main():
    t0 = time.time()
    stores, A, wins, db = load()
    cb = stores["coinbase"]
    lo = min(w["open_ts"] for w in wins) - 200
    hi = int(min(max(A), max(cb))) - 5
    wins = [w for w in wins if w["close_ts"] <= hi]
    print("windows", len(wins), mst(wins[0]["open_ts"]), "->", mst(wins[-1]["close_ts"]), flush=True)
    sig = sigma_series(cb, int(lo), hi)
    print("sigma", round(time.time() - t0, 1), flush=True)
    cs = CW.ConsState(CF.px_at, VEN)
    basis, base_sec = None, None
    spot_est = {}
    cons = {}
    bst = None
    burst_state = {}
    for sec in range(int(lo) - 1000, hi + 1):
        c = cs.step(stores, sec)
        if c is None:
            continue
        cons[sec] = c
        # basis EMA toward (official avg - mean consensus over the matching 60 s)
        a = A.get(sec)
        ea = sec - 2
        if a is not None and ea - 59 in cons and sec >= lo:
            vals = [cons.get(s) for s in range(ea - 59, ea + 1)]
            if all(v is not None for v in vals):
                b = a - sum(vals) / 60.0
                basis = b if basis is None else 0.985 * basis + 0.015 * b
        spot_est[sec] = c + (basis if basis is not None else 0.0)
        # burst hold (Binance taker volume)
        bst_ = stores["binance"]
        bs = int(P_CF["cf_burst_s"])
        bb, bsl = CF.side_sum(bst_, sec - bs, sec, 1), CF.side_sum(bst_, sec - bs, sec, 2)
        bu = 1 if bb >= P_CF["cf_burst_btc"] and bb > bsl else (-1 if bsl >= P_CF["cf_burst_btc"] and bsl > bb else 0)
        if bu:
            bst = (sec, bu, max(bb, bsl))
        burst_state[sec] = (bst[1], bst[2]) if bst and sec - bst[0] <= P_CF["cf_burst_hold_s"] else (0, 0.0)
    print("cons", round(time.time() - t0, 1), flush=True)
    W = []
    for w in wins:
        K, op, cl = w["strike"], int(w["open_ts"]), int(w["close_ts"])
        secs = [s for s in range(op, cl + 1) if s in A]
        xs = [(s, A[s] - K) for s in secs]
        ev = cross_events(xs, secs, P_CW["cw_db_usd"])
        # spot-level crosses: consensus spot estimate vs strike, same rule
        ev_spot = cross_events([(s, spot_est[s] - K) for s in secs if s in spot_est], secs, P_CW["cw_db_usd"])
        cfs = {}
        for s in secs:
            if abs(A[s] - K) > P_CW["cw_zone_usd"] + 40:
                continue
            cf = CF.confirm(stores, s, sig[s], P_CF)
            fb = CF.failed_breakout(cb, s, P_CF)
            cf["fb"] = list(fb)
            braw = spot_est[s]
            ba, bq = burst_state[s]
            wl = CF.warnings(cf, braw, A[s], cf["fb"], None, ba, bq, P_CF)
            cfs[s] = {"dir": cf["dir"], "strength": cf["strength"], "move_usd": cf["move_usd"], "H": cf["H"], "label": cf["label"],
                      "agree": cf["agree"], "avail": cf["avail"], "wl": [{"key": x["key"], "side": x["side"]} for x in wl]}
        W.append({"ticker": w["ticker"], "open": op, "close": cl, "K": K, "result": w["result"], "yes_above": w["yes_above"],
                  "secs": secs, "A": {s: A[s] for s in secs}, "ev": ev, "ev_spot": ev_spot, "cf": cfs})
        print(w["ticker"], "secs", len(secs), "cf", len(cfs), "cross", [(mst(a), d) for a, d, _ in ev], "spot", len(ev_spot),
              round(time.time() - t0, 1), flush=True)
    # BOSS's own P(YES) and Kalshi mid (ticks; box clock -> exchange time)
    for w in W:
        rows = db.execute("SELECT ts,p_yes,yes_bid,yes_ask FROM ticks WHERE ticker=? ORDER BY ts", (w["ticker"],)).fetchall()
        w["ticks"] = [(r["ts"] - SKEW, r["p_yes"], ((r["yes_bid"] + r["yes_ask"]) / 2) if (r["yes_bid"] is not None and r["yes_ask"] is not None) else None) for r in rows]
    pickle.dump({"W": W, "cons": {s: v for s, v in cons.items() if s >= lo - 200}, "spot_est": {s: v for s, v in spot_est.items() if s >= lo - 200},
                 "sig": sig}, open(os.path.join(HERE, "prep.pkl"), "wb"))
    print("saved", round(time.time() - t0, 1))


if __name__ == "__main__":
    main()
