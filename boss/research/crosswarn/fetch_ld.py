#!/usr/bin/env python3
"""Fetch Kalshi PUBLIC live_data 1s series (the 60s-average BRTI that settles KXBTC15M) for every window logged today."""
import json, sqlite3, urllib.request, time, sys
db = sqlite3.connect("file:/workspace/boss/data/boss.sqlite?mode=ro", uri=True)
wins = db.execute("select ticker, close_ts, strike from windows order by close_ts").fetchall()
def g(p):
    rq = urllib.request.Request("https://api.elections.kalshi.com/trade-api/v2" + p, headers={"User-Agent": "Mozilla/5.0"})
    return json.load(urllib.request.urlopen(rq, timeout=20))
ser = {}
# one event per hour covers 3601 s; fetch every 4th window's event, plus the last, then union
evs = sorted({t.rsplit("-", 1)[0] for t, _, _ in wins})
done = 0
for ev in evs:
    try:
        d = g("/live_data/events/" + ev)
        for p in d["live_data"]["details"]["timeseries"]:
            ser[int(p["t"] // 1000)] = p["v"]
        done += 1
    except Exception as e:
        print("fail", ev, e)
    time.sleep(0.25)
json.dump({"A": {str(k): v for k, v in sorted(ser.items())}, "wins": [{"ticker": t, "close": c, "K": k} for t, c, k in wins]},
          open("/workspace/boss/research/crosswarn/ld.json", "w"))
print("events", done, "/", len(evs), "secs", len(ser), min(ser), max(ser))
