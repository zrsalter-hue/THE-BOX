#!/usr/bin/env python3
"""Applies the strike-cross warning (crosswarn.py) to /workspace/boss/engine.py. Aborts if already applied."""
import re, sys
p = "/workspace/boss/engine.py"
s = open(p).read()
if "crosswarn" in s:
    sys.exit("already applied")

def rep(old, new, count=1):
    global s
    if s.count(old) != count:
        sys.exit("anchor count %d != %d: %r" % (s.count(old), count, old[:80]))
    s = s.replace(old, new)

rep("import confirm as CFM", "import crosswarn as CWN  # strike-cross warning (shared with research/crosswarn/*.py)\nimport confirm as CFM")
rep("    **CFM.DEFAULTS,\n", "    **CFM.DEFAULTS,\n    **CWN.DEFAULTS,\n")
rep('"shadow_call", "shadow_conf", "model_version"]\nwith DBL:',
    '"shadow_call", "shadow_conf", "model_version",\n            "cw_level", "cw_p30", "cw_p60", "cw_eta", "cw_dir", "cw_spot_k", "cw_avg_k", "cw_exit_shadow"]\nwith DBL:')
cc = '''
CW = {"cons": None, "mem": None, "tk": None, "last_sec": None, "res": None, "res_sec": None, "err_t": 0.0}


def cross_compute(now, mk, P, bt, sig, SHd):
    """STRIKE-CROSS WARNING (crosswarn.py): P(the 60 s average crosses the strike within 30 s / 60 s), ETA, level
    NONE/WATCH/WARNING/CROSSING with hysteresis. A display + log feature: it never changes P(YES)."""
    sec = int(now)
    if CW["res_sec"] == sec and CW["tk"] == mk["ticker"] and CW["res"] is not None:
        return CW["res"]
    try:
        if CW["tk"] != mk["ticker"]:
            CW["tk"], CW["mem"], CW["res"] = mk["ticker"], CWN.new_mem(), None
        if CW["cons"] is None:
            CW["cons"] = CWN.ConsState(CFM.px_at, list(VS))
        cs = CW["cons"]
        last = CW["last_sec"]
        s0 = sec if (last is None or sec - last > 120) else last + 1
        for s_ in range(s0, sec + 1):
            cs.step(VS, s_)
        CW["last_sec"] = sec
        sk = S.get("clock_skew") or 0.0
        ta = int(bt + sk)                    # official point time on the box clock (stores are keyed on the box clock)
        cf = (SHd or {}).get("cf")
        wl = (SHd or {}).get("warnings") or []
        res = CWN.assess(sec, mk["strike"], P, min(ta, sec), cs.cons, sig, cf, wl, CFG, CW["mem"])
        res["strike"] = mk["strike"]
        res["spot_adj"] = round(res["spot"] + res["corr"], 2) if res.get("spot") is not None else None
        res["spot_k"] = round(res["spot_adj"] - mk["strike"], 2) if res.get("spot_adj") is not None else None
        res["stale"] = (now - bt) > CFG["stale_after_s"]
        res["warm"] = res.get("spot") is None and res["side"] != 0 and abs(res["avg_minus_K"]) <= CFG["cw_zone_usd"]
        sig_txt = []
        if cf and cf.get("dir"):
            sig_txt.append("confirmed %s %s move (%s/%s venues, %+.0f USD/%ss)" % ("up" if cf["dir"] > 0 else "down", "STRONG" if cf.get("label") == "CONFIRMED STRONG" else "LIGHT",
                                                                              cf.get("agree"), cf.get("avail"), cf.get("move_usd", 0), cf.get("H")))
        for w_ in wl:
            wd = -1 if w_["side"] == "YES" else 1
            if res["side"] and wd == -res["side"]:
                sig_txt.append(w_["key"])
        if res.get("spot_across"):
            sig_txt.append("spot already across the strike")
        res["signals"] = sig_txt
        CW["res"], CW["res_sec"] = res, sec
        return res
    except Exception as ex:
        if time.time() - CW["err_t"] > 60:
            CW["err_t"] = time.time()
            log(f"[crosswarn] error {ex!r}")
            traceback.print_exc()
        return None


def compute(now, mk):'''
rep("\ndef compute(now, mk):", cc)
rep('    MV = CFG.get("model_version", "current")\n    if MV == "confirmed" and SH:',
    '    CX = cross_compute(now, mk, P, bt, sig, SH)\n    MV = CFG.get("model_version", "current")\n    if MV == "confirmed" and SH:')
rep('"confirm": (SH or {}).get("cf"), "cone_strength": (SH or {}).get("cone_strength"),\n    }',
    '"confirm": (SH or {}).get("cf"), "cone_strength": (SH or {}).get("cone_strength"), "cross": CX,\n    }')
post = '''
def cross_post(M, mk, now):
    """Log WARNING / CROSSING onsets (events table + extra log row) and, only when cw_exit_shadow is on, the SHADOW
    EXIT / entry-veto a cross warning against the position or call would have caused (never acts on paper trades)."""
    CX = M.get("cross")
    if not CX:
        return
    lv = CX.get("level", 0)
    prev = W.get("cw_level", 0)
    ch = M.setdefault("_changes", [])
    tk = mk["ticker"]
    arrow = "DOWN" if CX.get("dir", 0) < 0 else "UP"
    t_ = W.get("trade")
    pos = (t_["side"] if t_ and t_["status"] == "open" else None)
    call = (W.get("call") or {}).get("side")
    sk_ = CX.get("spot_k")
    sk_txt = ("%+.1f" % sk_) if sk_ is not None else "n/a"
    eta_txt = ("~%ss (%s)" % (CX["eta_s"], CX["eta_kind"])) if CX.get("eta_s") else "n/a"
    det = ("avg %+.1f vs strike, spot %s; P30 %.0f%% P60 %.0f%% ETA %s; v15 %+.2f/s; signals: %s; call %s%s"
           % (CX["avg_minus_K"], sk_txt, CX["p30"] * 100, CX["p60"] * 100, eta_txt, CX.get("v15") or 0.0,
              ", ".join(CX.get("signals") or []) or "none", M.get("call"), (" pos " + pos) if pos else ""))
    if lv == 2 and prev < 2:
        add_event(now, tk, "XWARN", arrow, M["brti"], M["p_yes"], arrow + " CROSS WARNING: " + det)
        ch.append("xwarn")
    if lv >= 3 and prev < 3:
        add_event(now, tk, "XCROSSING", arrow, M["brti"], M["p_yes"], arrow + " AVERAGE CROSSING STRIKE: " + det)
        ch.append("xcrossing")
    if CX.get("flipped"):
        add_event(now, tk, "XCROSSED", "DOWN" if CX.get("crossed_dir", 0) < 0 else "UP", M["brti"], M["p_yes"],
                  "average is now >= %.0f USD on the other side of the strike (%+.1f); warned beforehand: %s" % (CFG["cw_db_usd"], CX["avg_minus_K"], "yes" if prev >= 2 else "no"))
        ch.append("xcrossed")
    W["cw_level"] = lv
    if CFG.get("cw_exit_shadow") and lv >= 2 and CX.get("side"):
        ya = 1 if mk["yes_above"] else 0
        winside = lambda sd: (1 if ya else -1) if sd == "YES" else (-1 if ya else 1)
        if pos and winside(pos) == CX["side"] and not W.get("cw_xexit"):
            bid = mk.get("yes_bid") if pos == "YES" else mk.get("no_bid")
            ent = t_["entry_price"]
            hyp = (bid - ent - (t_.get("entry_fee") or 0) - kfee(bid)) if bid else None
            W["cw_xexit"] = True
            add_event(now, tk, "XEXIT_SHADOW", pos, M["brti"], M["p_yes"],
                      "SHADOW EXIT %s (paper, not executed): cross %s L%d | bid=%s entry=%s hyp_pnl=%s | %s" % (pos, arrow, lv, bid, ent, hyp if hyp is None else round(hyp, 4), det))
        if t_ and t_["status"] == "open" and not W.get("cw_xveto") and abs(now - t_["entry_ts"]) <= 2 and winside(t_["side"]) == CX["side"]:
            W["cw_xveto"] = True
            add_event(now, tk, "XVETO_SHADOW", t_["side"], M["brti"], M["p_yes"],
                      "SHADOW VETO of entry %s (paper, not executed): cross %s L%d was in force at entry | %s" % (t_["side"], arrow, lv, det))
        if call and not W.get("cw_xcall") and winside(call) == CX["side"]:
            W["cw_xcall"] = True
            add_event(now, tk, "XCALL_SHADOW", call, M["brti"], M["p_yes"],
                      "SHADOW: cross %s L%d is against the active LEAN %s (call would be withdrawn) | %s" % (arrow, lv, call, det))

'''
rep("\ndef log_row(M, mk, now):", post + "\ndef log_row(M, mk, now):")
rep("    decide(M, mk, now)\n    sec = int(now)", "    decide(M, mk, now)\n    try:\n        cross_post(M, mk, now)\n    except Exception as ex:\n        log(f'[crosswarn] post error {ex!r}')\n    sec = int(now)")
rep('        "shadow_call": SH.get("call"), "shadow_conf": SH.get("conf"), "model_version": M.get("model_version"),\n    })',
    '        "shadow_call": SH.get("call"), "shadow_conf": SH.get("conf"), "model_version": M.get("model_version"),\n    })\n'
    '    CXr = M.get("cross") or {}\n'
    '    row.update({"cw_level": CXr.get("level"), "cw_p30": CXr.get("p30"), "cw_p60": CXr.get("p60"), "cw_eta": CXr.get("eta_s"),\n'
    '                "cw_dir": CXr.get("dir"), "cw_spot_k": CXr.get("spot_k"), "cw_avg_k": CXr.get("avg_minus_K"),\n'
    '                "cw_exit_shadow": 1 if CFG.get("cw_exit_shadow") else 0})')
rep('        out["early_warnings"] = SHd.get("warnings")\n', '        out["early_warnings"] = SHd.get("warnings")\n    out["cross"] = M.get("cross") if live else None\n')
rep('        d["venues"] = {n: {"ok": v["ok"], "age": round(now - v["last"], 1) if v["last"] else None} for n, v in VSTAT.items()}',
    '        d["venues"] = {n: {"ok": v["ok"], "age": round(now - v["last"], 1) if v["last"] else None} for n, v in VSTAT.items()}\n        d["cross"] = M.get("cross")')
open(p, "w").write(s)
print("patched")
