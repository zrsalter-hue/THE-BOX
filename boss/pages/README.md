# BOSS public page (GitHub Pages)

Live: https://zrsalter-hue.github.io/THE-BOX/boss/

This is the BOSS dashboard running entirely in the browser, so it works when the BOSS box is off.
It is served the same way as the other always-on page in this repo (BTC CVD Watch at
https://zrsalter-hue.github.io/THE-BOX/): a static file on the `gh-pages` branch, with in-browser JavaScript calling
public market-data APIs. There is no server, no API key, and no account.

**PAPER ONLY.** It never places orders. Its paper trades and P&L are kept in each browser's localStorage, so a phone
and a laptop each keep their own ledger, and trading happens only while the page is open.

## Data
- Kalshi public API on the **demo host** (`demo-api.kalshi.co`). That host allows browser (CORS) requests and mirrors
  the production KXBTC15M tickers, strikes (`floor_strike`), settlement results, and the official `live_data` series
  (the CF Benchmarks BRTI 60-second average that settles the market) exactly. The production host
  (`api.elections.kalshi.com`) refuses requests from web pages, so the bid/ask quotes here come from the demo order
  book. That book tracks the live quotes within a few cents but is not the live book.
- Raw spot and taker flow come from public exchange WebSockets: Coinbase, Kraken, Bitstamp, Binance (data-stream.binance.vision),
  Bybit and OKX, wherever the viewer's network can reach them.
- Regime (E) and the slow volatility reference come from Coinbase public candles.

## Files
- `engine.js`: browser port of engine.py (the "current" A-F model, settlement lock, calls/exits/vetoes, paper trades),
  confirm.py (move confirm) and crosswarn.py (strike-cross warning). It builds the same payload the local server's /api/dash returns.
- `build.py`: builds the public `index.html` from `../web/index.html` plus `engine.js`.
- `index.html`: the built page. A copy is published at `gh-pages:/boss/index.html`.

Rebuild: `python3 build.py index.html`, then copy the result to `boss/index.html` on `gh-pages` (branch, PR, merge).
