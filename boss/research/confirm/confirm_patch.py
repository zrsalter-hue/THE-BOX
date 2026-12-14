#!/usr/bin/env python3
"""Confirmed-move SHADOW model patch for BOSS engine.py (Dec 13, 2026). Idempotency guard: aborts if already applied."""
import re, sys
P = "/workspace/boss/engine.py"
s = open(P).read()
if "import confirm as CFM" in s:
    sys.exit("already patched")


def rep(old, new, count=1):
    global s
    n = s.count(old)
    if n != count:
        sys.exit(f"anchor found {n}x (want {count}): {old[:90]!r}")
    s = s.replace(old, new)


# 1. imports + config
rep("from zoneinfo import ZoneInfo\n", "from zoneinfo import ZoneInfo\nsys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\nimport confirm as CFM  # confirmed-move SHADOW model (shared with research/confirm/backtest.py)\n")
rep('''    "veto_debounce_s": 3.0,
}''', '''    "veto_debounce_s": 3.0,
    # confirmed-move SHADOW model (Dec 13, 2026). "current" = A-F drive P(YES) exactly as before; the confirmed model is
    # computed, shown, logged and scored in shadow. "confirmed" = the confirmed model drives P(YES)/calls/paper trades.
    "model_version": "current", "venue_ws": True, "venue_keep_s": 1500,
    **CFM.DEFAULTS,
}''')

# 2. log columns (appended at the end) + tick columns + score columns
rep('''"row_reason", "data_age_ms", "compute_ms"]''', '''"row_reason", "data_age_ms", "compute_ms",
            "d_confirmed", "cf_agree", "cf_avail", "cf_dir", "cf_move_usd", "vol_factor", "cf_label", "warnings", "p_shadow",
            "shadow_call", "shadow_conf", "model_version"]''')
rep('''              "in_e", "in_f", "p_up", "p_lock", "model_mode"]''', '''              "in_e", "in_f", "p_up", "p_lock", "model_mode", "p_shadow", "d_shadow", "cf_agree", "cf_avail", "vol_factor"]''')
rep('''            "CREATE INDEX IF NOT EXISTS sp_tk ON score_points(ticker);")
''', '''            "CREATE INDEX IF NOT EXISTS sp_tk ON score_points(ticker);")
        for tbl, cols in (("scores", ["brier_shadow", "n_shadow", "brier_model_s", "brier_market_s"]), ("score_points", ["p_shadow"])):
            have = {r[1] for r in DB.execute(f"PRAGMA table_info({tbl})").fetchall()}
            for c in cols:
                if c not in have:
                    DB.execute(f"ALTER TABLE {tbl} ADD COLUMN {c}")
''')

# 3. multi-venue trade feeds
VENUES = r'''

# ----------------------------------------------------------------------------- data: multi-venue trades (confirmed-move SHADOW model)
# Public trade WebSockets, read-only, no keys. One in-memory store per venue: {box-clock second: [last px, taker buy BTC,
# taker sell BTC, total BTC]} (exchange timestamps mapped onto the box clock with the measured skew). Pruned to venue_keep_s.
VS = {n: {} for n in ("coinbase", "binance", "kraken", "bitstamp", "bybit", "okx")}
VSTAT = {n: {"ok": False, "n": 0, "last": 0.0, "detail": "starting", "url": None, "lag_ms": None} for n in VS}
VENUE_WS = {
    "coinbase": ("wss://ws-feed.exchange.coinbase.com", {"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["matches"]}),
    "binance": ("wss://data-stream.binance.vision/ws/btcusdt@aggTrade", None),
    "kraken": ("wss://ws.kraken.com/v2", {"method": "subscribe", "params": {"channel": "trade", "symbol": ["BTC/USD"], "snapshot": False}}),
    "bitstamp": ("wss://ws.bitstamp.net", {"event": "bts:subscribe", "data": {"channel": "live_trades_btcusd"}}),
    "bybit": ("wss://stream.bybit.com/v5/public/spot", {"op": "subscribe", "args": ["publicTrade.BTCUSDT"]}),
    "okx": ("wss://ws.okx.com:8443/ws/v5/public", {"op": "subscribe", "args": [{"channel": "trades", "instId": "BTC-USDT"}]}),
}


def vs_add(name, ts_ex, px, qty, buy):
    now = time.time()
    sk = S.get("clock_skew")
    t = (ts_ex + sk) if (ts_ex and sk is not None) else now
    t = min(t, now)
    sec = int(t)
    st = VS[name]
    a = st.get(sec)
    if a is None:
        st[sec] = a = [px, 0.0, 0.0, 0.0]
    a[0] = px
    if buy:
        a[1] += qty
    else:
        a[2] += qty
    a[3] += qty
    v = VSTAT[name]
    v["n"] += 1
    v["last"] = now
    v["lag_ms"] = round(max(0.0, now - t) * 1000)


def _vparse(name, d):
    """-> list of (exchange ts seconds, px, qty BTC, taker_is_buy)."""
    out = []
    if name == "coinbase":
        if d.get("type") == "match":  # 'side' is the MAKER side -> taker buy when maker side is 'sell'
            out.append((parse_ts(d.get("time")), fnum(d.get("price")), fnum(d.get("size")), d.get("side") == "sell"))
    elif name == "binance":
        if d.get("e") == "aggTrade":  # m = buyer is maker -> taker sell
            out.append(((d.get("T") or 0) / 1000.0, fnum(d.get("p")), fnum(d.get("q")), not d.get("m")))
    elif name == "kraken":
        if d.get("channel") == "trade" and d.get("type") == "update":
            for x in d.get("data") or []:
                out.append((parse_ts(x.get("timestamp")), fnum(x.get("price")), fnum(x.get("qty")), x.get("side") == "buy"))
    elif name == "bitstamp":
        if d.get("event") == "trade":
            x = d.get("data") or {}
            out.append(((fnum(x.get("microtimestamp")) or 0) / 1e6, fnum(x.get("price")), fnum(x.get("amount")), x.get("type") == 0))
    elif name == "bybit":
        if str(d.get("topic", "")).startswith("publicTrade"):
            for x in d.get("data") or []:
                out.append(((x.get("T") or 0) / 1000.0, fnum(x.get("p")), fnum(x.get("v")), x.get("S") == "Buy"))
    elif name == "okx":
        if (d.get("arg") or {}).get("channel") == "trades":
            for x in d.get("data") or []:
                out.append(((fnum(x.get("ts")) or 0) / 1000.0, fnum(x.get("px")), fnum(x.get("sz")), x.get("side") == "buy"))
    return out


async def _venue(name, url, sub):
    import websockets
    back = 1.0
    while True:
        try:
            async with websockets.connect(url, open_timeout=10, ping_interval=20, max_size=2 ** 22) as ws:
                if sub:
                    await ws.send(json.dumps(sub))
                VSTAT[name].update(url=url, detail="connected")
                back = 1.0
                lastping = time.time()
                while True:
                    msg = await asyncio.wait_for(ws.recv(), timeout=30)
                    if name in ("bybit", "okx") and time.time() - lastping > 20:
                        await ws.send('{"op":"ping"}' if name == "bybit" else "ping")
                        lastping = time.time()
                    if not isinstance(msg, str) or msg in ("pong",):
                        continue
                    try:
                        d = json.loads(msg)
                    except ValueError:
                        continue
                    if not isinstance(d, dict):
                        continue
                    for ts, px, q, buy in _vparse(name, d):
                        if px and q:
                            vs_add(name, ts, px, q, buy)
        except Exception as ex:
            VSTAT[name].update(ok=False, detail=f"reconnecting in {back:.0f}s: {ex!r}"[:160])
            await asyncio.sleep(back)
            back = min(60.0, back * 2)


def venues_ws():
    """All venue trade sockets on one asyncio loop (own thread). The Coinbase ticker socket that feeds the raw-spot
    reference is untouched; this is a separate 'matches' socket for trade sizes."""
    try:
        import websockets  # noqa: F401
    except Exception as e:
        for n in VSTAT:
            VSTAT[n]["detail"] = f"websockets module missing: {e!r}"
        return

    async def run():
        await asyncio.gather(*[_venue(n, u, sub) for n, (u, sub) in VENUE_WS.items()])
    asyncio.run(run())


def venues_status_once():
    now = time.time()
    for n, v in VSTAT.items():
        fresh = now - v["last"] <= 15
        v["ok"] = fresh
        fb = now - v.get("fallback", 0) <= 10
        det = (f"live: {v['n']:,} trades, last {now - v['last']:.1f}s ago, exch->box {v['lag_ms']} ms" if fresh
               else (v["detail"] if v["n"] == 0 else f"stale {now - v['last']:.0f}s; {v['detail']}"))
        if fb:
            det += " (price fallback: screener flow.json mid)"
        src_set("venue_" + n, fresh or fb, det)
    cut = int(now) - int(CFG["venue_keep_s"])
    for st in VS.values():
        try:
            for k in [k for k in list(st) if k < cut]:
                st.pop(k, None)
        except RuntimeError:
            pass


def _flow_combine(now):'''
rep("\n\ndef _flow_combine(now):", VENUES)

# 4. screener: bias/flags + price fallback for venues whose own socket is stale
rep('''    sc, it = fl.get("scores") or {}, fl.get("interp") or {}
    if now - t <= 20 and sc.get("bull") is not None:
        sf = {"bias": (fnum(sc.get("bull")) or 0) / 100 - (fnum(sc.get("bear")) or 0) / 100,
              "headline": it.get("headline") or it.get("condition"), "strength": fnum(it.get("strength")), "t": t}''', '''    mids = pr.get("mids") or {}
    if now - t <= 4:
        for vn, key in (("binance", "binance_spot"), ("bybit", "bybit"), ("coinbase", "coinbase")):
            mv = fnum(mids.get(key))
            if mv and now - VSTAT[vn]["last"] > 5:
                sec = int(min(t, now))
                if sec not in VS[vn]:
                    VS[vn][sec] = [mv, 0.0, 0.0, 0.0]
                VSTAT[vn]["fallback"] = now
    sc, it = fl.get("scores") or {}, fl.get("interp") or {}
    if now - t <= 20 and sc.get("bull") is not None:
        flags = []
        for a in fl.get("active") or []:
            if not isinstance(a, dict) or a.get("stage") not in ("watch", "confirmed"):
                continue
            dr = str(a.get("dir") or "").lower()
            dr = "down" if dr in ("down", "bear", "short", "-1", "sell") else ("up" if dr in ("up", "bull", "long", "1", "buy") else None)
            if dr:
                flags.append({"dir": dr, "text": f"{a.get('label') or a.get('pid')} ({a.get('stage')})"[:60]})
        sf = {"bias": (fnum(sc.get("bull")) or 0) / 100 - (fnum(sc.get("bear")) or 0) / 100,
              "headline": it.get("headline") or it.get("condition"), "strength": fnum(it.get("strength")), "t": t, "flags": flags}''')

# 5. shadow compute + model switch
SHADOW = r'''

def shadow_compute(now, mk, T, pA, pre, c_raw, e_raw, unc, sd, near, braw, avg60, sig, rev, rev_detail, pcross, d, fresh):
    """Confirmed-move SHADOW model (confirm.py): same core A and crossover B; D' = confirmed raw-spot move x confirmation x
    volume factor; E weight cf_e_weight (0); F only when the confirmed spot direction agrees; C' = cf_flow_w_old*C +
    cf_flow_w_ex*exchange flow. Early warnings are vetoes / confidence caps on the SHADOW call only."""
    B, Cc, D, E, F = pre
    sec = int(now)
    c = S.get("cf_cache")
    if c and c[0] == sec:
        cf = c[1]
    else:
        t0 = time.time()
        cf = CFM.confirm(VS, sec, sig, CFG)
        cf["fb"] = list(CFM.failed_breakout(VS["coinbase"], sec, CFG))
        if cf["burst"]:
            S["burst"] = (now, cf["burst"], max(cf["burst_buy10"], cf["burst_sell10"]))
        cf["calc_ms"] = round((time.time() - t0) * 1000, 2)
        S["cf_cache"] = (sec, cf)
    bst = S.get("burst")
    bact, bq = (bst[1], bst[2]) if bst and now - bst[0] <= CFG["cf_burst_hold_s"] else (0, 0.0)
    sf = S.get("sflow")
    scr = {"bias100": sf["bias"] * 100, "flags": sf.get("flags") or []} if sf and now - sf["t"] <= 20 else None
    WL = CFM.warnings(cf, braw, avg60, cf.get("fb"), scr, bact, bq, CFG)
    sh = CFM.shadow_inputs(cf, pA, B, c_raw, F, e_raw, unc, T, sd, near, CFG)
    p_up_s, eff = CFM.blend(pA, B, sh["C"], sh["D"], sh["E"], sh["F"], T, CFG)
    ya = mk["yes_above"]
    p_yes_s = p_up_s if ya else 100 - p_up_s
    rev_s = bool(rev and sh["F"])
    margin = abs(p_yes_s - 50)
    if not fresh:
        lvl, why = 0, "data stale"
    elif rev_s:
        lvl, why = 0, "reversal confirmed by spot: " + rev_detail
    elif margin >= 30 and pcross <= 0.25:
        lvl, why = 2, f"{abs(d):,.0f} USD from strike, cross risk {pcross * 100:.0f}%"
    elif margin >= 15 and pcross <= CFG["cross_lock"]:
        lvl, why = 1, f"{abs(d):,.0f} USD cushion, cross risk {pcross * 100:.0f}%"
    else:
        lvl, why = 0, f"too close to call ({abs(d):,.0f} USD from strike)"
    side_up = p_up_s >= 50
    agree = cf["dir"] == (1 if side_up else -1)
    adj = 0
    if fresh and margin >= 5:
        if cf["dir"] and agree:
            adj = 1 if cf["label"] == "CONFIRMED STRONG" else -1
        elif cf["dir"]:
            adj = -1
        elif cf["agree"] == 1:
            adj = -1
    lvl2 = max(0, min(2, lvl + adj))
    call_side = ("YES" if p_yes_s >= 50 else "NO")
    for w in WL:
        if w["kind"] == "cap" and w["side"] == call_side:
            lvl2 = 0
    adj_txt = {1: "raised: confirmed heavy-volume move with the call", -1: ("lowered: " + (
        "light-volume move" if (cf["dir"] and agree) else ("confirmed move against the call" if cf["dir"] else "single-venue (unconfirmed) move"))), 0: ""}[adj]
    conf_s = ["LOW", "MEDIUM", "HIGH"][lvl2]
    cmin = CFG["call_min_prob"]
    cand = "YES" if p_yes_s >= cmin else ("NO" if p_yes_s <= 100 - cmin else None)
    call_s, call_why = "NO CALL", f"P(YES) {p_yes_s:.0f}% inside {100 - cmin}-{cmin}"
    if cand:
        blk = None
        if not fresh:
            blk = "stale data"
        elif pcross > CFG["cross_lock"]:
            blk = f"cross risk {pcross * 100:.0f}%"
        elif rev_s:
            blk = "reversal confirmed by spot"
        else:
            for w in WL:
                if w["kind"] == "veto" and w["side"] == cand:
                    blk = f"{w['key']}: {w['text']}"
                    break
        if blk:
            call_why = f"LEAN {cand} vetoed ({blk})"
        else:
            call_s, call_why = f"LEAN {cand}", f"P({cand}) {p_yes_s if cand == 'YES' else 100 - p_yes_s:.0f}%"
    cone_strength = cf["strength"] * (1 if agree else (-1 if cf["dir"] else 0))
    inputs = {"A": (pA - 0.5) * 100, **eff}
    return {"p_up": p_up_s, "p_yes": p_yes_s, "inputs": inputs, "conf": conf_s, "conf_base": ["LOW", "MEDIUM", "HIGH"][lvl],
            "conf_reason": why + ((" | " + adj_txt) if adj_txt else ""), "conf_adj": adj, "call": call_s, "call_reason": call_why,
            "warnings": WL, "cf": cf, "cone_strength": round(cone_strength, 3), "d_raw": round(sh["d_raw"], 2), "rev": rev_s,
            "detail": {"D": f"{cf['label']} {cf['agree']}/{cf['avail']} venues, {cf['H']}s move {cf['move_usd']:+.0f} USD, vol x{cf['vol_ratio']:.2f} -> factor {cf['vol_factor']:.2f}",
                       "C": f"{CFG['cf_flow_w_old']:g}xC + {CFG['cf_flow_w_ex']:g}x exch flow (imb {cf['flow_imb']:+.2f})",
                       "E": f"weight {CFG['cf_e_weight']:g}", "F": "kept (spot agrees)" if sh["F"] else ("zeroed: spot does not confirm" if F else "no snap-back")}}


def compute(now, mk):'''
rep("\n\ndef compute(now, mk):", SHADOW)

rep('''    # final-3-minute blend: the settlement-window probability drives P(YES)
    late = T <= CFG["late_window_s"]''', '''    _pre = (B, Cc, D, E, F)  # pre-blend inputs for the shadow model
    # final-3-minute blend: the settlement-window probability drives P(YES)
    late = T <= CFG["late_window_s"]''')
rep('''    p_lock_yes = (pA * 100) if mk["yes_above"] else 100 - pA * 100
''', '''    p_lock_yes = (pA * 100) if mk["yes_above"] else 100 - pA * 100
    fresh_ = (now - bt) <= CFG["stale_after_s"] and (now - mt) <= 30
    try:
        SH = shadow_compute(now, mk, T, pA, _pre, c_raw, e_raw, unc, sd, near, braw, P, sig, rev, rev_detail, pcross, d, fresh_)
    except Exception as ex:
        SH = None
        if time.time() - S.get("sh_err_t", 0) > 60:
            S["sh_err_t"] = time.time()
            log(f"[shadow] error {ex!r}")
            traceback.print_exc()
    MV = CFG.get("model_version", "current")
    if MV == "confirmed" and SH:
        SH["alt"] = {"label": "PREVIOUS MODEL (current A-F)", "p_up": p_up, "p_yes": p_yes,
                     "inputs": {"A": A, "B": B, "C": Cc, "D": D, "E": E, "F": F}}
        p_up, p_yes = SH["p_up"], SH["p_yes"]
        B, Cc, D, E, F = (SH["inputs"][k] for k in "BCDEF")
        rev = SH["rev"]
''')
rep('''    else:
        conf, why = "LOW", f"too close to call: {abs(d):,.0f} USD from strike, cross risk {pcross * 100:.0f}%"
''', '''    else:
        conf, why = "LOW", f"too close to call: {abs(d):,.0f} USD from strike, cross risk {pcross * 100:.0f}%"
    if MV == "confirmed" and SH:
        conf, why = SH["conf"], SH["conf_reason"]
''')
rep('''        "edge_yes": (p_yes - ya * 100) if ya else None, "edge_no": ((100 - p_yes) - na * 100) if na else None,
    }''', '''        "edge_yes": (p_yes - ya * 100) if ya else None, "edge_no": ((100 - p_yes) - na * 100) if na else None,
        "shadow": SH, "model_version": MV, "warnings": (SH or {}).get("warnings") or [],
        "confirm": (SH or {}).get("cf"), "cone_strength": (SH or {}).get("cone_strength"),
    }''')

# 6. decide: early-warning vetoes only when the confirmed model is live
rep('''        if rev:
            return "reversal warning (" + M["rev_detail"] + ")"
        return None''', '''        if rev:
            return "reversal warning (" + M["rev_detail"] + ")"
        if M.get("model_version") == "confirmed":
            for w_ in M.get("warnings") or []:
                if w_["kind"] == "veto" and w_["side"] == s:
                    return f"early warning {w_['key']} ({w_['text']})"
        return None''')

# 7. ticks + minute_log
rep('''        x("INSERT INTO ticks(ts,ticker,p_yes,p_cross,brti,secs_left,yes_above,yes_bid,yes_ask,no_bid,no_ask,in_a,in_b,in_c,in_d,in_e,in_f,"
          "p_up,p_lock,model_mode) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
          (now, mk["ticker"], M["p_yes"], M["p_cross"], M["brti"], M["secs_left"], 1 if mk["yes_above"] else 0,
           mk.get("yes_bid"), mk.get("yes_ask"), mk.get("no_bid"), mk.get("no_ask"),
           i["A"], i["B"], i["C"], i["D"], i["E"], i["F"], M["p_up"], M["lock"]["p_lock_yes"], "late" if M["late"] else "full"))''', '''        SH = M.get("shadow") or {}
        cfx = SH.get("cf") or {}
        # p_shadow = the model NOT driving P(YES): the confirmed model while model_version=current, the old A-F if confirmed
        p_sh = (SH.get("alt") or {}).get("p_yes") if M.get("model_version") == "confirmed" else SH.get("p_yes")
        x("INSERT INTO ticks(ts,ticker,p_yes,p_cross,brti,secs_left,yes_above,yes_bid,yes_ask,no_bid,no_ask,in_a,in_b,in_c,in_d,in_e,in_f,"
          "p_up,p_lock,model_mode,p_shadow,d_shadow,cf_agree,cf_avail,vol_factor) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
          (now, mk["ticker"], M["p_yes"], M["p_cross"], M["brti"], M["secs_left"], 1 if mk["yes_above"] else 0,
           mk.get("yes_bid"), mk.get("yes_ask"), mk.get("no_bid"), mk.get("no_ask"),
           i["A"], i["B"], i["C"], i["D"], i["E"], i["F"], M["p_up"], M["lock"]["p_lock_yes"], "late" if M["late"] else "full",
           p_sh, (SH.get("inputs") or {}).get("D"), cfx.get("agree"), cfx.get("avail"), cfx.get("vol_factor")))''')
rep('''        "data_age_ms": r2(lat.get("data_age_ms"), 1), "compute_ms": r2(lat.get("compute_ms"), 2),
    }''', '''        "data_age_ms": r2(lat.get("data_age_ms"), 1), "compute_ms": r2(lat.get("compute_ms"), 2),
    }
    SH = M.get("shadow") or {}
    cfx = SH.get("cf") or {}
    row.update({
        "d_confirmed": r2((SH.get("inputs") or {}).get("D")), "cf_agree": cfx.get("agree"), "cf_avail": cfx.get("avail"),
        "cf_dir": cfx.get("dir"), "cf_move_usd": cfx.get("move_usd"), "vol_factor": cfx.get("vol_factor"), "cf_label": cfx.get("label"),
        "warnings": "|".join(f"{w_['key']}>{w_['side']}" for w_ in (SH.get("warnings") or [])),
        "p_shadow": r2(((SH.get("alt") or {}).get("p_yes") if M.get("model_version") == "confirmed" else SH.get("p_yes")), 1),
        "shadow_call": SH.get("call"), "shadow_conf": SH.get("conf"), "model_version": M.get("model_version"),
    })''')

# 8. scoring: shadow Brier on the same sampled points
rep('''            mm = (r["yes_bid"] + r["yes_ask"]) / 2 if r["yes_bid"] is not None and r["yes_ask"] is not None else None
            pts.append((r["ts"], r["secs_left"], r["p_yes"] / 100, mm, [r["in_" + k.lower()] for k in INKEYS]))''', '''            mm = (r["yes_bid"] + r["yes_ask"]) / 2 if r["yes_bid"] is not None and r["yes_ask"] is not None else None
            pts.append((r["ts"], r["secs_left"], r["p_yes"] / 100, mm, [r["in_" + k.lower()] for k in INKEYS],
                        r["p_shadow"] / 100 if r.get("p_shadow") is not None else None))''')
rep('''            pts.append((r["ts"], r["secs_left"], r["p_yes"] / 100, mm, [v or 0.0 for v in ins]))''', '''            pts.append((r["ts"], r["secs_left"], r["p_yes"] / 100, mm, [v or 0.0 for v in ins], None))''')
rep('''    sc = {"ticker": tk, "close_ts": w["close_ts"], "result": w["result"], "src": src, "n": len(pts), "n_mkt": len(mpts),
          "brier_model": _brier(pm, o), "brier_model_m": _brier([p[2] for p in mpts], o) if mpts else None,
          "brier_market": _brier([p[3] for p in mpts], o) if mpts else None, "loo": json.dumps(loo), "scored_ts": time.time()}
    with DBL:
        DB.execute("DELETE FROM score_points WHERE ticker=?", (tk,))
        DB.executemany("INSERT INTO score_points VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       [(tk, p[0], p[1], p[2], p[3], o, ya, *p[4]) for p in pts])
        DB.execute("INSERT OR REPLACE INTO scores VALUES(?,?,?,?,?,?,?,?,?,?,?)", tuple(sc[c] for c in
                   ["ticker", "close_ts", "result", "src", "n", "n_mkt", "brier_model", "brier_model_m", "brier_market", "loo", "scored_ts"]))''', '''    spts = [p for p in pts if p[5] is not None]
    smk = [p for p in spts if p[3] is not None]
    sc = {"ticker": tk, "close_ts": w["close_ts"], "result": w["result"], "src": src, "n": len(pts), "n_mkt": len(mpts),
          "brier_model": _brier(pm, o), "brier_model_m": _brier([p[2] for p in mpts], o) if mpts else None,
          "brier_market": _brier([p[3] for p in mpts], o) if mpts else None, "loo": json.dumps(loo), "scored_ts": time.time(),
          # shadow: scored on the points where it was logged (needs >= 50% of the window's points)
          "brier_shadow": _brier([p[5] for p in spts], o) if len(spts) >= max(3, len(pts) // 2) else None,
          "n_shadow": len(spts), "brier_model_s": _brier([p[2] for p in spts], o) if len(spts) >= max(3, len(pts) // 2) else None,
          "brier_market_s": _brier([p[3] for p in smk], o) if smk and len(spts) >= max(3, len(pts) // 2) else None}
    SCOLS = ["ticker", "close_ts", "result", "src", "n", "n_mkt", "brier_model", "brier_model_m", "brier_market", "loo", "scored_ts",
             "brier_shadow", "n_shadow", "brier_model_s", "brier_market_s"]
    with DBL:
        DB.execute("DELETE FROM score_points WHERE ticker=?", (tk,))
        DB.executemany("INSERT INTO score_points(ticker,ts,secs_left,p_model,p_market,outcome,yes_above,in_a,in_b,in_c,in_d,in_e,in_f,p_shadow)"
                       " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       [(tk, p[0], p[1], p[2], p[3], o, ya, *p[4], p[5]) for p in pts])
        DB.execute(f"INSERT OR REPLACE INTO scores({','.join(SCOLS)}) VALUES({','.join('?' * len(SCOLS))})", tuple(sc[c] for c in SCOLS))''')
rep('''        out["sources"] = {s: sum(1 for r in sc if r["src"] == s) for s in {r["src"] for r in sc}}
''', '''        out["sources"] = {s: sum(1 for r in sc if r["src"] == s) for s in {r["src"] for r in sc}}
        ss = [r for r in sc if r.get("brier_shadow") is not None]
        sh = {"windows": len(ss), "label": "SHADOW confirmed-move model (live, not driving P(YES))" if CFG.get("model_version") != "confirmed"
              else "PREVIOUS A-F model (shadow, live)"}
        if ss:
            sh["brier_shadow"] = sum(r["brier_shadow"] for r in ss) / len(ss)
            sh["brier_model_same_pts"] = sum(r["brier_model_s"] for r in ss) / len(ss)
            sm = [r for r in ss if r.get("brier_market_s") is not None]
            sh["brier_market_same_pts"] = sum(r["brier_market_s"] for r in sm) / len(sm) if sm else None
            sh["shadow_beats_model_windows"] = sum(1 for r in ss if r["brier_shadow"] < r["brier_model_s"])
            sh["shadow_beats_market_windows"] = sum(1 for r in sm if r["brier_shadow"] < r["brier_market_s"])
            sh["per_window"] = [{"ticker": r["ticker"], "result": r["result"], "shadow": round(r["brier_shadow"], 4),
                                 "model": round(r["brier_model_s"], 4), "market": r["brier_market_s"] and round(r["brier_market_s"], 4)} for r in ss[-10:]]
            spts = [r for r in pts if r.get("p_shadow") is not None]
            sh["calibration_shadow"] = _calib(spts, "p_shadow")
        out["shadow"] = sh
''')
rep('''    out["reweight_proposal_ready"] = bool(prop) and n >= CFG["reweight_min_windows"]''', '''    try:
        with open(os.path.join(BASE, "research", "confirm", "backtest_result.json")) as f:
            bt_ = json.load(f)
        key_ = "fitted incl. persist (momentum term fitted)"
        tb = bt_["tables"][key_]
        out["shadow_backtest"] = {p_: {v: round(tb[p_][v]["brier"], 4) for v in ("current", "confirmed")} | {"market": round(tb[p_]["current"]["brier_market"], 4)}
                                  for p_ in tb}
        out["shadow_backtest"]["params"] = bt_.get("best_free_persist")
    except Exception:
        pass
    out["reweight_proposal_ready"] = bool(prop) and n >= CFG["reweight_min_windows"]''')

# 9. API
rep('''    out["latency"] = M.get("lat")''', '''    SHd = M.get("shadow") if live else None
    out["model_version"] = CFG.get("model_version", "current")
    if SHd:
        cfx = SHd.get("cf") or {}
        alt = SHd.get("alt")
        out["shadow"] = {"label": "SHADOW (confirmed-move model, not driving P(YES))" if not alt else "PREVIOUS MODEL (current A-F, shadow)",
                         "p_yes": r2(alt["p_yes"] if alt else SHd["p_yes"], 1),
                         "call": None if alt else SHd["call"], "call_reason": None if alt else SHd["call_reason"],
                         "confidence": SHd["conf"], "confidence_reason": SHd["conf_reason"],
                         "inputs_pts": {k: r2(v, 1) for k, v in ((alt or {}).get("inputs") or SHd["inputs"]).items()}}
        out["move_confirmation"] = {k: cfx.get(k) for k in ("label", "dir", "agree", "avail", "conf", "move_usd", "H", "thr_usd", "vol_ratio",
                                                            "vol_factor", "strength", "flow_imb", "burst", "venues", "calc_ms")}
        out["early_warnings"] = SHd.get("warnings")
    out["venues"] = {n: {"ok": v["ok"], "trades": v["n"], "last_age_s": round(now - v["last"], 1) if v["last"] else None,
                         "detail": v["detail"], "url": VENUE_WS[n][0]} for n, v in VSTAT.items()}
    out["latency"] = M.get("lat")''')
rep('''                                            "veto", "edge_yes", "edge_no", "flow", "sigma_1m_bps", "ts")}''', '''                                            "veto", "edge_yes", "edge_no", "flow", "sigma_1m_bps", "ts", "model_version", "warnings",
                                            "cone_strength")}
        SHd = M.get("shadow") or {}
        if SHd:
            d["model"]["shadow"] = {k: SHd.get(k) for k in ("p_yes", "call", "call_reason", "conf", "conf_base", "conf_adj", "conf_reason",
                                                            "inputs", "detail", "cone_strength", "alt")}
            cfx = dict(SHd.get("cf") or {})
            cfx.pop("vol_parts", None)
            d["model"]["confirm"] = cfx
        d["venues"] = {n: {"ok": v["ok"], "age": round(now - v["last"], 1) if v["last"] else None} for n, v in VSTAT.items()}''')

# 10. threads
rep('''    if CFG["coinbase_ws"]:
        threading.Thread(target=coinbase_ws, name="coinbase_ws", daemon=True).start()''', '''    if CFG["coinbase_ws"]:
        threading.Thread(target=coinbase_ws, name="coinbase_ws", daemon=True).start()
    if CFG.get("venue_ws", True):
        threading.Thread(target=venues_ws, name="venues_ws", daemon=True).start()
    loop("venues", venues_status_once, 5.0)''')
rep('''    log(f"BOSS engine starting (PAPER ONLY) on http://{CFG['host']}:{CFG['port']}/  min_edge={CFG['min_edge_pts']} pts")''', '''    log(f"BOSS engine starting (PAPER ONLY) on http://{CFG['host']}:{CFG['port']}/  min_edge={CFG['min_edge_pts']} pts"
        f"  model_version={CFG.get('model_version')} (confirmed-move model {'LIVE' if CFG.get('model_version') == 'confirmed' else 'in SHADOW'})")''')
open(P, "w").write(s)
print("patched OK", len(s))
