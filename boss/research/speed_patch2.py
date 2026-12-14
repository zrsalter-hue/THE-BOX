import sys
P="/workspace/boss/engine.py"; src=open(P).read()
def rep(o,n):
    global src
    assert src.count(o)==1, o[:80]
    src=src.replace(o,n)
rep('''def coinbase_ws():''', '''def clock_once():
    """Measure box-clock minus exchange (Coinbase /time) offset, RTT-corrected. The box clock runs ~3 s fast; exchange
    timestamps are shifted onto the box clock with this offset so data-age numbers are real. Never touches the system clock."""
    t0 = time.time()
    d = get_json("https://api.exchange.coinbase.com/time", 4)
    t1 = time.time()
    ep = fnum(d.get("epoch"))
    if not ep or t1 - t0 > 1.0:
        return
    off = (t0 + t1) / 2 - ep
    with L:
        h = S.setdefault("skew_hist", deque(maxlen=7))
        h.append(off)
        S["clock_skew"] = sorted(h)[len(h) // 2]
    src_set("clock_skew", True, f"box clock is {S['clock_skew'] * 1000:+.0f} ms vs Coinbase /time (rtt {(t1 - t0) * 1000:.0f} ms)")


def coinbase_ws():''')
rep('''                        ts = parse_ts(d.get("time")) or now
                        if add_raw(min(ts, now), (a + b) / 2, "Coinbase WebSocket ticker"):''', '''                        ts = parse_ts(d.get("time"))
                        with L:
                            sk = S.get("clock_skew")
                        ts = (ts + sk) if (ts and sk is not None) else now  # exchange time on the box clock
                        if add_raw(min(ts, now), (a + b) / 2, "Coinbase WebSocket ticker"):''')
rep('''    loop("latlog", latlog_once, 60)''', '''    loop("latlog", latlog_once, 60)
    loop("clock", clock_once, 60)''')
rep('''        out["spot_ref"] = {"src": S["raw_src"], "age_s": round(now - S["raw_t"], 2) if S["raw_t"] else None, "ws_msgs": S.get("ws_n", 0)}''',
    '''        out["spot_ref"] = {"src": S["raw_src"], "age_s": round(now - S["raw_t"], 2) if S["raw_t"] else None, "ws_msgs": S.get("ws_n", 0),
                           "box_clock_minus_exchange_ms": round(S["clock_skew"] * 1000) if S.get("clock_skew") is not None else None}''')
open(P,"w").write(src); print("ok")
