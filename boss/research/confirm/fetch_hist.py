#!/usr/bin/env python3
"""Fetch historical public exchange trades/candles (no keys, read-only) for the BOSS confirmed-momentum backtest.
Output: hist/<venue>.json = {sec: [last_px, taker_buy_btc, taker_sell_btc, total_btc]} (true exchange epoch seconds)."""
import json, sys, time, urllib.request, os, threading
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hist")
T0 = int(sys.argv[1]) if len(sys.argv) > 1 else 1797191400   # 12:50 MST Dec 13 2026
T1 = int(sys.argv[2]) if len(sys.argv) > 2 else int(time.time()) - 5
def get(u, tries=8):
    for i in range(tries):
        try:
            r = urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "BOSS-backtest/1.0 (read-only)"}), timeout=25)
            return json.loads(r.read())
        except Exception as e:
            err = e; time.sleep(1 + i)
    raise RuntimeError(f"fail {u}: {err!r}")
def save(name, d):
    with open(os.path.join(OUT, name + ".json"), "w") as f:
        json.dump(d, f)
    print(name, "saved", len(d), "secs", flush=True)
def add(d, t, p, q, buy, keep_first=False):
    s = int(t)
    a = d.get(s)
    if a is None:
        a = d[s] = [p, 0.0, 0.0, 0.0]
    elif not keep_first:
        a[0] = p
    if buy: a[1] += q
    else: a[2] += q
    a[3] += q
def binance():
    d = {}; st = T0 * 1000
    while st < T1 * 1000:
        k = get(f"https://data-api.binance.vision/api/v3/klines?symbol=BTCUSDT&interval=1s&startTime={st}&limit=1000")
        if not k: break
        for r in k:
            s = r[0] // 1000
            if s > T1: break
            v, tb = float(r[5]), float(r[9])
            if v > 0: d[s] = [float(r[4]), tb, v - tb, v]
        st = k[-1][0] + 1000
        time.sleep(0.1)
    save("binance", d)
def okx():
    d = {}; after = (T1 + 1) * 1000
    while True:
        k = get(f"https://www.okx.com/api/v5/market/history-candles?instId=BTC-USDT&bar=1s&limit=100&after={after}")["data"]
        if not k: break
        for r in k:
            s = int(r[0]) // 1000
            v = float(r[5])
            if v > 0 and s >= T0: d[s] = [float(r[4]), None, None, v]
        after = int(k[-1][0])
        if after // 1000 < T0: break
        time.sleep(0.11)
    save("okx", d)
def coinbase():
    d = {}; cur = None; n = 0
    while True:
        u = "https://api.exchange.coinbase.com/products/BTC-USD/trades?limit=1000" + (f"&after={cur}" if cur else "")
        tr = get(u)
        if not tr: break
        from datetime import datetime
        mn = 1e18
        for x in tr:
            t = datetime.fromisoformat(x["time"].replace("Z", "+00:00")).timestamp()
            mn = min(mn, t)
            if T0 <= t <= T1: add(d, t, float(x["price"]), float(x["size"]), x["side"] == "sell", keep_first=True)  # side = maker side
        cur = tr[-1]["trade_id"]
        n += 1
        if n % 50 == 0: print("coinbase", n, mn, flush=True)
        if mn < T0: break
        time.sleep(0.12)
    # trades come newest first; last price per second must be the newest trade in that second -> redo order-aware
    save("coinbase", d)
def kraken():
    d = {}; since = T0 * 10**9
    while True:
        r = get(f"https://api.kraken.com/0/public/Trades?pair=XBTUSD&since={since}&count=1000")
        if r.get("error"): print("kraken err", r["error"]); time.sleep(3); continue
        res = r["result"]; key = [k for k in res if k != "last"][0]; tr = res[key]
        if not tr: break
        for p, q, t, side, *_ in tr:
            if t > T1: break
            add(d, t, float(p), float(q), side == "b")
        since = int(res["last"])
        if tr[-1][2] >= T1 or len(tr) < 2: break
        time.sleep(1.1)
    save("kraken", d)
def bitstamp():
    d = {}
    tr = get("https://www.bitstamp.net/api/v2/transactions/btcusd/?time=day")
    for x in sorted(tr, key=lambda z: int(z["tid"])):
        t = int(x["date"])
        if T0 <= t <= T1: add(d, t, float(x["price"]), float(x["amount"]), x["type"] == "0")
    save("bitstamp", d)
ths = [threading.Thread(target=f) for f in (binance, okx, coinbase, kraken, bitstamp)]
[t.start() for t in ths]; [t.join() for t in ths]
print("ALL DONE", flush=True)
