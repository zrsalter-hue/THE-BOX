# BOSS — paper-only Kalshi KXBTC15M prediction dashboard

BOSS watches Kalshi's 15-minute Bitcoin market (series **KXBTC15M**) and shows a live dashboard with
P(YES settles), a probability cone, model inputs, a settlement lock, a scorecard, a confirmed-move
SHADOW model and a strike-cross warning.

**PAPER ONLY.** BOSS never places real orders, holds no API keys and only reads public market data
(Kalshi public trade API, public exchange WebSockets/REST). Do not add credentials.

## Requirements
- Python 3.10+ (developed on 3.13)
- `pip install -r requirements.txt` (only third-party runtime dependency: `websockets`;
  `numpy` is only needed by the research backtests)

## Run
```bash
cd boss
pip install -r requirements.txt
./start.sh          # starts run.sh, which keeps engine.py alive and restarts it if it exits
# dashboard: http://127.0.0.1:8770/
./stop.sh           # stops only BOSS's own processes
./restart.sh
```
The scripts assume the folder is `/workspace/boss` (they `cd` there); edit the `cd` line if you
put it elsewhere. Runtime files are created in `data/` and `logs/` (ignored by git).

Optional: BOSS can read (never write) state files of a separate local screener under
`/workspace/btc15-screener-data/` and falls back to polling Kalshi/exchange data directly when
they are missing. Port 8770 is BOSS's own.

## Files
- `engine.py` — data feeds, model, paper-trade logic, HTTP/SSE dashboard server
- `confirm.py` — confirmed-move SHADOW model logic
- `crosswarn.py` — strike-cross warning logic
- `web/` — dashboard
- `config.json` — settings (`model_version` is `"current"`; `"cw_exit_shadow"` is `false`)
- `research/` — backtest and patch scripts plus small result JSON
- `README.txt` — detailed notes on the model and upgrades
