#!/usr/bin/env python3
"""Shadow EXIT/veto backtest: what a cross warning against the open paper position (or against a new entry) would have done
to today's paper trades. Paper research only."""
import json, math, os, sys, pickle, sqlite3, statistics
sys.path.insert(0, "/workspace/boss")
import crosswarn as CW
import fit as F
from fit import W, mst, levels, HERE
SKEW = 3.15
FD = pickle.load(open(os.path.join(HERE, "fit.pkl"), "rb"))
CS = FD["cs"]
Pq = json.load(open(os.path.join(HERE, "cw_params.json")))
db = sqlite3.connect("file:/workspace/boss/data/boss.sqlite?mode=ro", uri=True)
db.row_factory = sqlite3.Row
trades = [dict(r) for r in db.execute("select * from trades where status in ('exited','settled','closed') or exit_price is not null or result is not null order by entry_ts")]
byw = {w["ticker"]: w for w in W}
LV = {}


def fee(p):
    return math.ceil(0.07 * p * (1 - p) * 100 - 1e-9) / 100.0


rows = []
tot_act = tot_exit = tot_veto_keep = 0.0
for tr in trades:
    w = byw.get(tr["ticker"])
    if not w or tr["pnl"] is None:
        continue
    if tr["ticker"] not in LV:
        LV[tr["ticker"]] = levels(w, CS[tr["ticker"]], Pq)
    L, SD = LV[tr["ticker"]]
    ya = 1 if w["yes_above"] else 0
    win_side = (1 if ya else -1) if tr["side"] == "YES" else (-1 if ya else 1)
    t_in = int(tr["entry_ts"] - SKEW)
    t_out = int((tr["exit_ts"] or w["close"] + SKEW) - SKEW)
    # veto at entry: warning against the position already in force
    veto = L.get(t_in, 0) >= 2 and SD.get(t_in) == win_side
    first = None
    for t in range(t_in + 1, min(t_out, w["close"]) + 1):
        if L.get(t, 0) >= 2 and SD.get(t) == win_side:
            first = t
            break
    hyp = tr["pnl"]
    px = None
    if first is not None and (tr["exit_ts"] is None or first < t_out):
        # hypothetical exit at the side's bid in the nearest tick at/after "first"
        col = "yes_bid" if tr["side"] == "YES" else "no_bid"
        r = db.execute("select %s from ticks where ticker=? and ts>=? and %s is not null order by ts limit 1" % (col, col), (tr["ticker"], first + SKEW)).fetchone()
        if r:
            px = r[0]
            hyp = px - tr["entry_price"] - tr["entry_fee"] - fee(px)
    rows.append((tr["ticker"], tr["side"], tr["entry_price"], mst(t_in), "veto" if veto else "", mst(first) if first else "-", px, tr["pnl"], hyp, tr["exit_reason"] or tr["result"]))
    tot_act += tr["pnl"]
    tot_exit += hyp
    tot_veto_keep += 0.0 if veto else tr["pnl"]
print("%-26s %-4s %-5s %-8s %-5s %-9s %-6s %-8s %-8s" % ("window", "side", "entry", "in(MST)", "veto?", "1st warn", "bid", "actual$", "w/exit$"))
for r in rows:
    print("%-26s %-4s %-5.2f %-8s %-5s %-9s %-6s %+8.3f %+8.3f  %s" % (r[0], r[1], r[2], r[3], r[4], r[5], ("%.2f" % r[6]) if r[6] else "-", r[7], r[8], str(r[9])[:40]))
print("TRADES %d | actual P&L %+.2f | with shadow EXIT %+.2f | with entry VETO only %+.2f | exits triggered %d | vetoes %d" % (
    len(rows), tot_act, tot_exit, tot_veto_keep, sum(1 for r in rows if r[6]), sum(1 for r in rows if r[4])))
n_up = sum(1 for r in rows if r[6] and r[8] > r[7]); n_dn = sum(1 for r in rows if r[6] and r[8] < r[7])
print("shadow exit improved %d trades, worsened %d" % (n_up, n_dn))
