BOSS - master KXBTC15M prediction model (PAPER ONLY)
=====================================================
Dashboard + API : http://127.0.0.1:8770/   (/api/state, /api/dash, /api/health)
Start           : /workspace/boss/start.sh     (setsid nohup run.sh -> restart-on-crash loop -> engine.py)
Stop / restart  : /workspace/boss/stop.sh  /  /workspace/boss/restart.sh   (only touch BOSS's own pids)
Config          : /workspace/boss/config.json  (min_edge_pts=5, call_min_prob=60, cross_lock=0.45, ...; restart to apply)

Data (read-only, no keys, never places orders):
 - BRTI: btc15-screener chart.json via inotify (official Kalshi live_data CF Benchmarks BRTI) when <=2s old (speed upgrade);
   otherwise BOSS polls Kalshi public live_data directly; last resort = BOSS composite
   (median Coinbase/Kraken/Bitstamp/Gemini mids). Paxos/itBit and LMAX have no reachable public REST here.
 - Market/strike/bid/ask/orderbook/trades/settlement: Kalshi public trade-api v2 (floor_strike; NO MARKET on listing gaps).
 - Order flow: screener flow.json (spot+futures, read-only) 50% + Kalshi 2m taker imbalance 30% + Kalshi top-5 book 20%.
 - Regime: Binance BTCUSDT 4h/5m klines (fallback Kraken OHLC).
Model: A core (60s-average settlement, realized vol) + B reflection-principle cross damp + C flow (<=6) +
 D momentum (<=10) + E regime (<=5) + F reversal -> one P(UP). Fibonacci / golden-ratio = dashboard visuals only.

Files:
 engine.py            engine + HTTP server
 web/index.html       dashboard (self-contained canvas, no CDN)
 data/boss.sqlite     minute_log, ticks, events, trades, windows (persistent)
 logs/minute_log_YYYY-MM-DD.csv  one row per minute (result + settle price backfilled at settlement)
 logs/events.csv      calls / exits / vetoes / paper entries / settlements
 logs/paper_trades.csv
 logs/engine.log, logs/wrapper.log

== Phase 4 upgrades (Dec 13, 2026) ==
SETTLEMENT RULE (Kalshi, quoted): market rules_primary: "If the simple average of the sixty seconds of CF Benchmarks' BRTI
before <close> is at least the simple average of the sixty seconds of CF Benchmarks' BRTI before <open>, then the market
resolves to Yes." rules_secondary: "At the last minute before expiration, 60 RTI prices are collected. The official and final
value is the average of these prices, rounded to the nearest 2 decimal places." Contract terms
https://assets.kalshi.com/contract_terms/CRYPTO.pdf: "simple average of the CF <cryptocurrency> <index> for the 60 seconds prior to <time>".
FINDING: Kalshi's live_data value (what BOSS plots as BRTI) is already the rolling 60s average; its value at close-1s
equals expiration_value exactly. Raw BRTI is estimated as Coinbase mid (screener flow.json, read-only) + basis.
LATE-WINDOW MATH (input A): before the last minute: settle ~ N(raw, sigma^2*tau + sigma^2*20.5 + 1^2).
Inside the last minute: k = observed seconds, observed sum = 60*S(latest) - estimated raw for pre-window seconds still in S,
required avg R = (60K - obs_sum)/(60-k), P = 1 - Phi((R - raw)/sqrt(sigma^2*r/3 + 0.25)).
BLEND: T > 180s: P(UP) = 50 + A + B + C + D + E + F (unchanged). T <= 180s: P(UP) = P_lock + resid,
resid = clamp(w*(B+C+D+E+F), +-3 pts), w = 0.25*(T-60)/120 (0 in the final 60s). Stored inputs are the effective ones.
D: D = D_raw * clip(|raw-K|/typical 1-min move,0,1) * clip(activity vs norm,0,1), cap +-10; within one typical 1-min move
of the strike D can't push P past 60/40 by itself.
FEES: fee = ceil_to_$0.0001(M * 0.07 * P * (1-P)) (Kalshi fee schedule PDF, M from /series/KXBTC15M fee_multiplier).
Series refresh every 30 min, PDF every 6h; cached values in data/fee_schedule.json. Paper entry only if
edge > fee(ask) + (ask-bid)/2 + 1c (in points). Logged per minute row: req_edge_yes/no, fee_yes_c/no_c.
SCORECARD: at each settlement the 15s ticks (or minute rows for old windows) are scored: Brier model vs Kalshi mid at
the same timestamps, 10% calibration buckets, leave-one-out attribution per input. Tables scores/score_points.
After 300 scored windows a reweight proposal is written to data/reweight_proposal.json (70/30 time split) and
/api/state reweight_proposal_ready=true. Weights are NEVER switched automatically.

== Speed upgrade (Dec 13, 2026) ==  goal: < 1 s from a new price to the updated forecast on screen
Backups: research/engine.before_speed.py, research/index.before_speed.html, research/boss.before_speed.sqlite,
research/config.before_speed.json. Patch scripts: research/speed_patch*.py.
COLLECT
 - Screener (read-only): no HTTP to :8765 any more. engine.screener_watch() watches /workspace/btc15-screener-data with
   inotify (IN_MOVED_TO|IN_CLOSE_WRITE; fallback 25 ms mtime poll) and reads only flow.json / chart.json / state.json.
   The screener writes tmp+rename, so each event is a complete file; reads retry on partial/invalid JSON anyway. A 5 s
   safety re-read covers a lost watch. Measured cadence: flow.json ~0.5 s, chart.json and state.json ~1.9 s
   (screener's own 2 s poll), so the screener's BRTI is not sub-second. Read lag after a write ~5 ms.
 - BRTI (Kalshi live_data = rolling 60 s average): chart.json via inotify; when the newest official point is > 2 s old
   (was 5 s) BOSS polls Kalshi public live_data directly every 1 s. Points are appended incrementally (no rebuild).
 - Spot reference for raw BRTI (Coinbase mid + basis): Coinbase Exchange public WebSocket ticker (new, read-only,
   no keys) -> fallback screener flow.json Coinbase mid -> fallback Coinbase REST. The box clock runs ~3.1 s fast vs
   exchange time; clock_once() measures the offset every 60 s (Coinbase /time, RTT-corrected) and maps exchange
   timestamps onto the box clock. The system clock is never touched.
 - Kalshi (public, no keys): orderbook every 1 s (uncached -> live YES/NO bid/ask + top-5 imbalance), trades every 2 s
   (this endpoint costs 50 tokens), markets list every 5 s (CDN-cached 15 s anyway; every 1 s while no live market/strike),
   live_data ~1 s, settlement every 5 s. ~2 req/s total. Client token bucket kalshi_max_rps=6, keep-alive HTTPS, gzip,
   exponential backoff on 429 (1,2,4..30 s) and slow-down when X-RateLimit-Remaining < 120.
   Source: https://docs.kalshi.com/getting_started/rate_limits (token buckets, 10 tokens/request default, Basic read
   budget 200 tokens/s with 3 s burst, 429 has no Retry-After -> exponential backoff; unauthenticated requests use a
   separate IP budget, observed X-RateLimit-Limit 600 = 200/s x 3 s). The IP budget is shared with the other bots on this box.
 - Everything stays in memory: per-second spot map, incremental BRTI deque, cached sigma/activity per second,
   in-memory P(YES) ribbon, cached events/P&L/last-5 (invalidated on every event).
RELAY
 - GET /api/stream = Server-Sent Events. One payload is built per compute and pushed to every client (latest-only).
   Dashboard uses EventSource (auto-reconnect) + a watchdog that reconnects and fetches /api/dash if 4 s pass silently.
 - Forecast recomputed every 1 s (aligned) AND immediately on any new price/quote (throttled to 4/s, model_min_gap_s).
 - minute_log: a row every 15 s (log_every_s) + an extra row the moment the call, an EXIT or the veto changes.
   New veto reasons are debounced 3 s (veto_debounce_s) so a P(YES) sitting on 40/60 doesn't flip the reason every second;
   calls and EXITs are instant. New columns appended at the end (old columns unchanged): p_1m, p_2m, row_reason,
   data_age_ms, compute_ms. CSV rows are appended; the day file is rewritten once per run and at settlement.
   ticks: 1 row/s; scoring still samples ticks every >=15 s, so Brier/calibration/attribution are unchanged.
 - Header LATENCY cell: total ms (green, red > 1000), "data X . calc Y" and "browser +Z" (wire + render).
   data age = ms since the newest source price timestamp (normally the Coinbase WS tick); calc = compute + payload build.
   GET /api/latency?s=300 -> median/p95 of data age, compute, serialize, BRTI age, spot age, total, and browser
   wire/render/end-to-end (the page reports samples to /api/clientlat every 10 s). engine.log gets a "LAT 60s" line each minute.
PROJECTION
 - Volatility: EWMA of the last 60 one-second log moves of the spot reference, half-life 15 s, recomputed each second;
   floor = max(1.5 bps/min, 0.5 x the old 1m-close/5m-bar estimate). Used by A (core), B (crossover) and the cone.
   Falls back to the old estimate if < 20 one-second returns are available. /api/state "volatility" shows fast/slow/floor.
 - +1m and +2m forecasts added (gauge line, cone markers, /api/state p_1m/p_2m, log columns).
 - Cone is recomputed with every forecast (>= 1/s) and redrawn every frame.
 - Call change: call text and gauge panel flash instantly (CSS animation) + the gauge pulse ring; gauge number shows the
   new value immediately (needle animates).
Unchanged: settlement-lock late-window math, scorecard + reweight-after-300 (never auto-switches), fee edge rule, D scaling,
call/EXIT rules, paper trades (1 contract, one per market), settlement backfill.
Verify: debug/cdp_speed.py PORT OUT.png [SECONDS] (own headless Chrome, 1280x800: overlap/clip checks, console, latency).


CONFIRMED-MOVE SHADOW UPGRADE (Dec 13, 2026) - SHADOW ONLY, not driving P(YES)
 - Switch: config.json "model_version": "current" (default) | "confirmed". Live stays "current". To switch (only after
   Zach reviews the before/after): set "model_version": "confirmed", then ./restart.sh. In "confirmed" mode the
   confirmed-move model drives P(YES)/call/confidence and the old A-F model becomes the shadow.
 - New file confirm.py (shared by engine and backtest). Backups: research/*.before_confirm*.
 - Venue feeds (public WS, no keys): Coinbase matches, Binance aggTrade (data-stream.binance.vision), Kraken v2 trades,
   Bitstamp live_trades, Bybit spot publicTrade, OKX trades (wss://ws.okx.com/ws/v5/public, port 443). All 6 connected live.
   Failed earlier: stream.binance.com:9443, api.binance.com, OKX on 8443, Bybit REST kline (403). Backtest history:
   5 venues (no Bybit history). Screener mids are a price fallback only if a venue's own feed is stale > 5 s.
 - Confirmation: per venue move = px(now) - px(now-90 s). Noise threshold = max($5, 0.5 x base sigma x sqrt(90)),
   base sigma = 1 s Coinbase std over the 15 min before the move window. Confirmed if >= 2 venues move the same way
   beyond the threshold and outnumber the other way. conf = agree / available.
 - Volume: ratio = same-side taker volume over 90 s / median 90 s same-side sums over the last 15 min;
   vf = 0.25 + 0.75 x smoothstep((ratio - 0.75) / (2.0 - 0.75)), so light volume keeps 25%.., heavier volume -> 1.
 - D' = raw-spot move projected (persist 0.10, cap 300 s) x conf x vf, capped +/-10, near-strike 60/40 guard kept.
   E' = 0. F' = F only if its sign agrees with the raw-spot direction. C' = 0 (fit chose both C weights 0).
   Late window uses the same settlement-lock blend as the live model.
 - Labels: CONFIRMED STRONG (vf >= 0.75), CONFIRMED LIGHT, UNCONFIRMED.
 - Early warnings: GAP = |spot - 60 s avg| >= $15; FAILED BO = $25 off a 2-min high after a $60 run (and mirror for
   breakdowns); SCREENER bias +/-30 and its active flags; BURST = >= 20 BTC Binance taker volume one side in 10 s
   (held 90 s). Warnings veto/cap the shadow call/confidence; they only veto live calls in "confirmed" mode.
 - Shadow confidence: +1 level for a STRONG move with the call; -1 for LIGHT with the call, confirmed against the call,
   or a single-venue move; failed breakout on the call side caps at LOW.
 - Logging: minute_log + day CSV gained d_confirmed, cf_agree, cf_avail, cf_dir, cf_move_usd, vol_factor, cf_label,
   warnings, p_shadow, shadow_call, shadow_conf, model_version. ticks gained p_shadow, d_shadow, cf_agree, cf_avail,
   vol_factor. scores gained brier_shadow, n_shadow, brier_model_s, brier_market_s.
 - Dashboard: MOVE CONFIRM panel (venue chips, VENUES/VOLUME/STRENGTH bars, warning flags, label), magenta dashed
   SHADOW needle + shadow P/call/conf on the gauge, magenta shadow ticks on the input bars, cone shading/label follow
   move confirmation, scorecard rows "Shadow live" and "Shadow test" (backtest from research/confirm/backtest_result.json,
   re-read at each settlement).
 - Backtest: research/confirm/backtest.py (fetch_hist.py for exchange history). See backtest_final.out.

STRIKE-CROSS WARNING (Dec 13, 2026) - LIVE DISPLAY + LOG (does NOT change P(YES), calls or trades)
 - Zach: "Boss should not be allowing the price to cross strike ever with the absolute soonest warning of it."
 - Files: crosswarn.py (shared by engine + backtest), research/crosswarn/ (fetch_ld.py, prep.py, fit.py, fit2.py,
   shadow_exit_bt.py, engine_patch.py, html_patch.py, *.out). Backups: research/*.before_crosswarn.*
 - What is warned: Kalshi's published value (rolling 60 s average of BRTI; the settlement stat) crossing the strike.
   The average is a trailing mean (lags spot ~30 s + ~2 s publication lag), so the known spot path already says where the
   average will be for the next ~30 s. Projection: A(t+tau) = mean of the last 60 s of consensus spot (known part + spot held
   flat), anchored to the latest official value; sigma(tau) = sqrt(e0^2 + (k*sig_1s)^2 * tau^3/3/3600). P(cross within h)
   = max over tau<=h of erfc(d(tau)/(sd*sqrt2)) (touch probability), d = distance still to go on the established side.
 - Consensus spot = median over exchanges of (price - 10-min mean offset vs Coinbase) (Coinbase, Binance, Kraken, Bitstamp,
   Bybit, OKX) so one venue's spike cannot fake a cross.
 - Levels (hysteresis: hold 12 s, release below 50% of the entry threshold): WATCH p30>=0.03 or p60>=0.55;
   WARNING p30>=0.20 or p60>=0.95; CROSSING = the average is on/over the strike, or the projected path touches it within 4 s.
   "Side" is established at >= $5 from the strike; a CROSS EVENT is the average going >= $5 beyond the strike on the other side
   (time = the real zero crossing).
 - Fitted/tuned on the first 20 windows (13:00-18:00 MST): spot-velocity/acceleration extrapolation, the confirmed-move boost
   and the early-warning logit terms all fit to 0 (they did not improve the 30/60 s log-loss); sigma multiplier 0.7. The
   signals are still shown in the banner tooltip and logged. Early warnings pointing toward the strike are listed, not weighted.
 - Dashboard: banner above the gauge ("v CROSS WARNING . ETA ~22s . 74%", amber/orange/red + flashing border), second line
   K / AVG-vs-strike / SPOT-vs-strike / P30 P60, "vs LEAN YES" when the call is at risk. Always visible, also against the call.
   ?xwdemo=1|2|3 on the page URL shows the three levels with synthetic values (display test only).
 - Events table: XWARN, XCROSSING (onsets), XCROSSED (average >= $5 over), and when cw_exit_shadow is on XEXIT_SHADOW /
   XVETO_SHADOW / XCALL_SHADOW (what a warning against the open paper position / entry / call would have done; never executed).
   minute_log + CSV columns appended: cw_level cw_p30 cw_p60 cw_eta cw_dir cw_spot_k cw_avg_k cw_exit_shadow.
 - Config: "cw_exit_shadow": false (default; shadow-only logging of would-be EXIT/veto), all other cw_* keys = thresholds above.
   "model_version" stays "current".
