"""Quick replay of an opposite-entry cooldown (analysis only; reads sqlite read-only).
Rule tested: after paper exits side S, a new entry on the OPPOSITE side is not allowed until C seconds after that exit.
Same-side re-entries keep the existing 5s cooldown. A blocked opposite entry is delayed to the first tick >= exit+C at which the
call side equals that side (the strategy wanted it), priced at that tick's ask, 1 contract (+adds dropped: conservative);
if the call never agrees again before the original trade ended, the entry is skipped. Exit = original exit time/price if the
original trade exited, else settlement. Fees as engine: ceil(0.07 p (1-p)) per contract."""
import sqlite3, math, bisect, sys, datetime
from zoneinfo import ZoneInfo
P = ZoneInfo("America/Phoenix")
DB = "/workspace/boss/data/boss.sqlite"
def fee(p):
    if not p or p <= 0 or p >= 1: return 0.0
    return math.ceil(round(0.07 * p * (1 - p) * 10000, 6)) / 10000.0
c = sqlite3.connect("file:%s?mode=ro" % DB, uri=True); c.row_factory = sqlite3.Row
T = [dict(r) for r in c.execute("select * from trades where status in ('exited','settled') order by id")]
Wn = {r["ticker"]: dict(r) for r in c.execute("select * from windows")}
ticks = {}
for r in c.execute("select ts,ticker,p_yes,yes_ask,no_ask from ticks order by ts"):
    ticks.setdefault(r["ticker"], []).append(dict(r))
calls = {}
for r in c.execute("select ts,ticker,side,kind from events where kind='CALL' order by ts"):
    calls.setdefault(r["ticker"], []).append((r["ts"], r["side"]))
byw = {}
for t in T: byw.setdefault(t["ticker"], []).append(t)

def call_at(tk, t):
    arr = calls.get(tk) or []
    i = bisect.bisect_right([a[0] for a in arr], t) - 1
    return arr[i][1] if i >= 0 else None

def tick_at(tk, t):
    arr = ticks.get(tk) or []
    i = bisect.bisect_left([a["ts"] for a in arr], t)
    return arr[i] if i < len(arr) else None

def run(C, since=None, keep_immediate=False):
    base = alt = 0.0; delayed = skipped = 0; n_aff = 0
    for tk, ts in byw.items():
        w = Wn.get(tk) or {}
        for i, t in enumerate(ts):
            if since and t["entry_ts"] < since: continue
            pnl = t["pnl"] or 0.0
            base += pnl
            if i == 0 or not ts[i-1]["exit_ts"] or ts[i-1]["side"] == t["side"]:
                alt += pnl; continue
            x = ts[i-1]["exit_ts"]; gap = t["entry_ts"] - x
            if gap >= C or (keep_immediate and gap < 1.5):
                alt += pnl; continue
            n_aff += 1
            t_new = x + C
            end = t["exit_ts"] if t["status"] == "exited" else w.get("close_ts")
            # find first tick >= t_new where call agrees with the side and before the original trade ended
            arr = ticks.get(tk) or []; tsl = [a["ts"] for a in arr]
            j = bisect.bisect_left(tsl, t_new); found = None
            while j < len(arr) and end and arr[j]["ts"] < end - 1:
                if call_at(tk, arr[j]["ts"]) == t["side"]:
                    found = arr[j]; break
                j += 1
            if not found:
                skipped += 1; continue
            ask = found["yes_ask"] if t["side"] == "YES" else found["no_ask"]
            if not ask or ask <= 0 or ask >= 1:
                skipped += 1; continue
            delayed += 1
            q = t["qty"] or 1
            if t["status"] == "exited":
                xp = t["exit_price"] or 0.0
                alt += (xp - ask - fee(ask) - fee(xp)) * q
            else:
                win = w.get("result") == t["side"]
                alt += ((1.0 if win else 0.0) - ask - fee(ask)) * q
    return dict(C=C, base=round(base, 2), alt=round(alt, 2), diff=round(alt - base, 2), affected=n_aff, delayed=delayed, skipped=skipped)

if __name__ == "__main__":
    today = datetime.datetime(2026, 12, 15, 0, 0, tzinfo=P).timestamp()
    for label, since in (("all history", None), ("Dec 15", today)):
        print("==", label)
        for ki in (False, True):
            print(" keep immediate flips:" if ki else " cooldown applies to immediate flips too:")
            for C in (0, 5, 10, 15, 20, 30, 45, 60):
                print("  ", run(C, since, ki))
