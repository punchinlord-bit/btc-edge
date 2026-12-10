# CLINE PROMPT — Install, verify and finish THE BLACK PEARL — DEAD RECKONING TERMINAL

Copy everything below the line into Cline (with Claude selected) from the root of the BTC-Edge repo
(`C:\Users\Admin\BTC`).

---

You are working in the BTC-Edge monorepo (the Black Pearl engine). Follow `.clinerules`. Your job is to
**install, verify against live data, and finish** a read-only trading terminal that has already been
written. **Do not rewrite it from scratch, and do not touch trading code.**

## 0. Hard rules
- This terminal is READ-ONLY. Never add any route, button or call that places, amends or cancels orders.
- Do NOT modify: bots (Shark, Whale-Shark, Quartermaster, Kraken), `execution/`, `connectors/kalshi_client.py`,
  `connectors/spot_feeds.py`, trading mode, kill switch, auth, wallets or databases.
- Never fabricate prices, candles, strikes or outcomes. Never relabel Coinbase or the engine's *synthetic BRTI*
  (`DualSpotFeed`, a Coinbase/Kraken/Bitstamp blend) as the official BRTI.
- Never print, log or commit secrets from `.env`. Credentials stay on the backend.
- Do not stop the running engine without asking me first. It trades.
- Do not declare anything complete without running it and showing the output.

## 1. What already exists (in this package, mirroring repo paths)
```
src/btc_edge/dead_reckoning/   models.py candles.py contracts.py feed_health.py lead_lag.py
                               adapters.py service.py routes.py __init__.py
src/btc_edge/web/templates/    terminal.html  terminal_chart.html
src/btc_edge/web/static/css/   dead-reckoning.css
src/btc_edge/web/static/js/dead-reckoning/  api.js charts.js format.js indicators.js guides.js main.js chart-main.js
tests/dead_reckoning/          test_dead_reckoning_core.py test_dead_reckoning_service.py
                               test_dead_reckoning_routes.py fixture_builder.py preview_server.py
                               js/indicators.test.mjs js/guides.test.mjs
docs/DEAD_RECKONING_TERMINAL.md
patches/app.py.patch           (adds the router + shutdown hook at the END of web/app.py)
patches/env.example.patch      (DEAD_RECKONING_* variables)
standalone/active-contract-chart.html
```
It uses the vendored `web/static/js/lightweight-charts.js` (v4.2.0) that is already in the repo.

## 2. Install
1. Check `git status`. If any of the files above already exist (they may have been installed), diff them first
   and keep the newer version. Do not create duplicates.
2. Copy the package files into the same paths in the repo.
3. Apply `patches/app.py.patch` and `patches/env.example.patch`. If the patch doesn't apply cleanly, append the
   "Dead Reckoning Terminal" block from the patch to the end of `src/btc_edge/web/app.py` by hand. It must stay wrapped
   in `try/except` so a failure can never take down the dashboard.
4. Do not add `tests/__init__.py`. The test files use unique basenames and import `fixture_builder` from their own folder.

## 3. Verify offline (must pass before going live)
```powershell
.venv\Scripts\activate
python -m pytest tests/dead_reckoning -q
node --test tests/dead_reckoning/js/indicators.test.mjs tests/dead_reckoning/js/guides.test.mjs
ruff check src/btc_edge/dead_reckoning tests/dead_reckoning
python -m pytest -q   # full suite: confirm nothing else regressed
```
Expected: all dead_reckoning tests pass, **including** `test_dead_reckoning_routes.py`, which needs FastAPI.
It was skipped in the build environment, so treat it as untested until it passes here. Fix any real failure in the
terminal code. Don't weaken tests.

## 4. Verify the endpoints and data against the official docs
Read these before changing any adapter. Don't guess fields:
- Kalshi market object / lifecycle: https://docs.kalshi.com/api-reference/market/get-market , https://docs.kalshi.com/getting_started/market_lifecycle
- BRTI WS channel: https://docs.kalshi.com/websockets/cfbenchmarks-value
- BRTI REST passthrough: https://docs.kalshi.com/cfbenchmarks/rest-passthrough
- Kalshi WS auth: https://docs.kalshi.com/getting_started/quick_start_websockets (sign `timestamp + "GET" + "/trade-api/ws/v2"`)
- Coinbase Exchange WS: https://docs.cdp.coinbase.com/exchange/websocket-feed/overview

Facts the build relies on. Confirm each one against live responses:
- `GET /markets?series_ticker=KXBTC15M&min_close_ts=..&max_close_ts=..` returns the current and next windows.
- `floor_strike` = price to beat. Prices are `*_dollars` strings; sizes are `*_fp`.
- Settlement: YES if the 60 s BRTI average before close ≥ the 60 s BRTI average before open.
- `cfbenchmarks_value` messages carry `msg.data` (a JSON string with `time`/`value`), `avg_60s_data` and, during the final
  minute only, `last_60s_windowed_average_15min`.
- `/cfbenchmarks/history/values?id=BRTI&timespan=HOUR&timestamp=<ISO>`: check the real response shape and that
  `parse_cf_history()` reads it. If the shape differs, fix the parser and add a fixture test from a REAL (redacted) sample.

## 5. Live verification WITHOUT disturbing the running engine
Start a second, web-only instance on another port. It imports the app but not the trading loop, and the terminal's feeds
are read-only:
```powershell
.venv\Scripts\activate
python -m uvicorn btc_edge.web.app:app --host 127.0.0.1 --port 8090
```
Then check and report actual values:
1. `GET http://127.0.0.1:8090/api/dead-reckoning/snapshot` (with `X-API-Key` if `DASHBOARD_API_KEY` is set). Confirm:
   - `contract.ticker` matches the market open on kalshi.com right now, and `contract.strike` matches its "Target price".
   - `contract.closeTs` matches the official close time, and the countdown agrees with Kalshi's.
   - `official.state` is `LIVE` and `official.spot.value` is within a few dollars of cfbenchmarks.com/BRTI.
     If it's `UNAVAILABLE`, report `official.unavailableReason` verbatim. That means the account isn't entitled to the
     CF Benchmarks passthrough. **Don't work around it.** Document it, and confirm the UI shows "OFFICIAL BENCHMARK
     UNAVAILABLE" with Coinbase labelled as PROXY.
   - `feeds.coinbase.state` is `LIVE`, and `comparison.absDiff` is plausible (a few dollars).
2. Open `http://127.0.0.1:8090/terminal` and `/terminal/chart` in a browser. Check that:
   - there are no console errors
   - candles update live and the 5S/15S/30S/1M/5M/15M buttons work
   - the strike line and the open/close markers line up with the Kalshi window
3. Wait through one 15-minute boundary and confirm the rollover:
   - the new ticker and strike appear
   - the old contract moves to the Captain's Log
   - the log shows the official outcome once Kalshi reports `determined`/`finalized` (not before)
   - the contract-price chart resets for the new ticker
4. Flow guides: confirm that TARGET equals the Kalshi target price, that SUPPORT/RESISTANCE match the window's
   low/high, and that SET ENTRY places and clears a line. Check that alerts fire only on real events (an explosive move,
   a strike or market flip, slippage conditions, the final minute) and don't spam. Their definitions are in
   docs/DEAD_RECKONING_TERMINAL.md. If live thresholds prove too noisy or too quiet, adjust ONLY the constants in
   guides.js and report what you changed and why.
5. Kill your network briefly, or block Coinbase, and confirm the feed goes RECONNECTING/STALE, never LIVE, and recovers.
6. Measure performance: CPU and memory of the 8090 process over 15 minutes, and WS message rate. Report real numbers.
7. Take screenshots at 1600×1000, 2560×1080 and 390×844. Save them to `reports/dead_reckoning/`.

Stop the 8090 instance when you're done.

## 6. Go live on the main dashboard
Only after I approve: restart the engine the normal way (README "Only ONE engine at a time"), then open
`http://localhost:8080/terminal` and `http://localhost:8080/terminal/chart`.

## 7. Optional follow-ups (ask before doing)
- If I want the standalone chart file hosted on another site, add CORS on the backend for that one origin only.
- Optional, disabled-by-default bot-activity markers, but only from a verified, existing event schema (read-only).

## 8. Report back
Give me:
- the list of changed files
- the exact test output
- the live values you checked against Kalshi and CF Benchmarks
- whether BRTI entitlement works
- screenshots
- known limitations

Don't mark anything complete that you didn't actually run.
