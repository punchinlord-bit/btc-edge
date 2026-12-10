# THE BLACK PEARL — DEAD RECKONING TERMINAL

A read-only Bitcoin market-intelligence terminal for Kalshi's 15-minute BTC markets
(series `KXBTC15M`). It's served by the existing dashboard at **`/terminal`**.

Kalshi is the primary market. The official settlement reference is the CF Benchmarks
Bitcoin Real-Time Index (BRTI). Coinbase BTC-USD is a separately labelled secondary feed.
The terminal **cannot trade**. It exposes only GET routes and a read-only WebSocket, and it
doesn't touch the bots, execution, the trading mode or the kill switch.

## Verified market facts (checked December 2026)

| Item | Finding | Source |
|---|---|---|
| Series | `KXBTC15M`. Each 15-minute window is its own market with `open_time` / `close_time`. | Kalshi API |
| Settlement | YES if the simple average of the 60 s of BRTI before **close** is at least the simple average of the 60 s of BRTI before **open**. | Kalshi contract terms / market rules |
| Price to beat | `floor_strike` on the market object (the target price). | Kalshi `GET /markets/{ticker}` |
| Lifecycle | `initialized → active (→ inactive) → closed → determined (→ disputed → amended) → finalized`. "settled" is only a list filter. | Kalshi market lifecycle docs |
| Official outcome | `result` (`yes`/`no`) once `determined`. `expiration_value` holds the official expiration value. | Kalshi Market object |
| BRTI access | Kalshi passes CF Benchmarks data through. WS channel `cfbenchmarks_value` (≈1 Hz, with trailing 60 s average and the quarter-hour final-minute average) and REST `GET /cfbenchmarks/history/values`. Both are authenticated with your Kalshi API key. | docs.kalshi.com/websockets/cfbenchmarks-value, /cfbenchmarks/rest-passthrough |
| Licensing | Direct CF Benchmarks data needs a CF licence. Through Kalshi it needs an authenticated Kalshi request **and the appropriate entitlement**. Kalshi's docs don't state redistribution terms. Treat BRTI values as **internal display only** and don't republish them publicly without checking Kalshi's Developer Agreement / CF Benchmarks terms. | cfbenchmarks.com, Kalshi docs |

**The existing engine's "Kalshi" spot (`DualSpotFeed`) is a *synthetic* composite**
(Coinbase 55% / Kraken 30% / Bitstamp 15%). It isn't BRTI. The terminal doesn't use it and never labels it as BRTI.

## Architecture

```
Kalshi REST (public) ──► KalshiMarketAdapter ─┐   discovery 10 s · active market + book 1 s
Kalshi WS cfbenchmarks_value ─► BenchmarkAdapter ┤  BRTI ticks + 60 s / final-minute averages
Kalshi REST /cfbenchmarks/history ─┘             │  backfill on start / reconnect
Coinbase WS matches/ticker/heartbeat ─► CoinbaseAdapter ┤ + REST trades backfill, REST 1m/5m/15m seed
                                                  ▼
                        TerminalService (single owner, one event loop)
            CandleBook · ContractStateManager · FeedHealth · LeadLagAnalyzer
                                                  ▼
             /api/dead-reckoning/* (REST)   /ws/dead-reckoning (deltas)
                                                  ▼
                       /terminal (Lightweight Charts v4.2, vendored)
```

Code: `src/btc_edge/dead_reckoning/` (`models`, `candles`, `contracts`, `feed_health`,
`lead_lag`, `adapters`, `service`, `routes`). Frontend: `web/templates/terminal.html`,
`web/static/css/dead-reckoning.css`, `web/static/js/dead-reckoning/*.js`.

Feeds start **lazily** on the first `/api/dead-reckoning/*` or WebSocket request and stop at
server shutdown.

### Data rules enforced in code
- Every observation carries its source, event timestamp, receipt timestamp, sequence/trade id and an exact `Decimal` price. UTC milliseconds are used internally.
- Candles: open = earliest event, close = latest event, high and low come from real observations. Duplicates are dropped and late or out-of-order events land in their own bucket. Gaps are reported and shown as gaps, never filled. Volume is `null` for BRTI, which has no volume.
- The first live bucket after joining mid-interval is flagged `partial` and drawn grey.
- BRTI and Coinbase candles are never merged. The Coinbase overlay is a separate thin line.
- A market's status never moves backwards, and a published strike is never cleared.
- Outcomes show only once Kalshi reports `determined`/`finalized`. Nothing is inferred from spot.
- Distance = reference − strike. If BRTI isn't available, the reference falls back to Coinbase and is labelled **PROXY DISTANCE**.
- Feed states: LIVE / DELAYED / STALE / RECONNECTING / UNAVAILABLE / DEMO. Thresholds: BRTI 3 s / 10 s, Coinbase 4 s / 12 s, Kalshi poll 4 s / 15 s. A disconnected or stale feed can't show LIVE.
- Lead/lag uses return cross-correlation on a 1 s grid. Stale points are excluded and 95% Fisher-z intervals are shown. It needs ≥300 paired returns, otherwise it shows `INSUFFICIENT DATA`. It also reports `NO MEASURABLE LEAD` when the peak can't be told apart from lag 0. It is measured on both event-time and arrival-time bases. No lead is hard-coded.

## Flow guides & cautions (GUIDES / ALERTS / SET ENTRY)
These all come from data already on screen. None of them is a trading signal.
| Element | Definition |
|---|---|
| TARGET | The official Kalshi strike (`floor_strike`), the price to beat |
| ENTRY | Your own marked level. Click **SET ENTRY**, then click the chart. It's stored per contract in this browser only. Click again to clear. |
| SUPPORT / RESISTANCE | The lowest low and highest high of the displayed source's candles since the contract opened |
| Explosive move ▲▼ | A bar whose true range is at least 3× the ATR(14) of the bars before it. Shown as a marker and an alert. |
| Strike flip ● | Closes crossing the strike inside the window. The live reference crossing it also triggers an alert. |
| Market flip | Kalshi YES mid crossing 50¢ |
| 1σ range to close | Last price ± realized vol (last 60 bars of log returns) × √(time left). A statistical band, not a forecast. |
| Slippage risk | YES spread ≥ 4¢, best bid/ask size under 25 contracts, a gap of 3¢ or more to the next ask, or a one-sided book |
| Knife-edge | Distance to target under 0.25σ of the range to close, in the last 3 minutes |
| Settlement window | The final 60 s, while Kalshi is averaging BRTI |
| Flow bar | Net move over 1m/5m, book pressure, support/resistance, distance from your entry, range to close, flip count and spread |
Alerts show as dismissible toasts, with a cooldown for each type.

## Configuration

These are added to `.env.example`. The terminal reuses `KALSHI_ACCESS_KEY_ID` / `KALSHI_PRIVATE_KEY`
(or `KALSHI_API_KEY_ID`) through `build_kalshi_signer_from_env()`. They stay on the server.

| Variable | Default | Meaning |
|---|---|---|
| `DEAD_RECKONING_KALSHI_ENV` | `prod` | `demo` switches REST + WS to Kalshi demo hosts |
| `DEAD_RECKONING_KALSHI_REST` / `_WS` | documented prod URLs | optional overrides |
| `DEAD_RECKONING_DEMO_FIXTURE` | blank | **testing only**: loads a synthetic fixture. Every feed shows DEMO and a banner says so |

Browser access uses the existing `DASHBOARD_API_KEY` (`X-API-Key` header / `?key=` on the WebSocket).
The terminal prompts for it and keeps it only in that browser's localStorage (`btcApiKey`).

## Running

```powershell
.venv\Scripts\activate
python scripts/run_engine.py      # existing engine + dashboard
# open http://localhost:8080/terminal
```

Layout preview without the engine (synthetic DEMO data, dev only):
```powershell
python tests/dead_reckoning/preview_server.py --port 8765   # http://127.0.0.1:8765/terminal
```

## Tests

```powershell
python -m pytest tests/dead_reckoning -q
node --test tests/dead_reckoning/js/indicators.test.mjs
```

## Known limitations
- **BRTI entitlement is unverified for your account.** If Kalshi rejects the `cfbenchmarks_value` subscription, the terminal shows `OFFICIAL BENCHMARK UNAVAILABLE` with the reason, and Coinbase is shown as a labelled proxy.
- BRTI resolution is 1 s (standard channel). Kalshi also offers `cfbenchmarks_value_5hz`, which isn't used because it doesn't carry the averaging fields.
- Contract-price history is recorded live by this server (1 s REST polls). Contracts that closed before the server started have no contract-price chart, though their strike and official outcome still show in the Captain's Log.
- Sub-minute Coinbase candles start when the server starts, plus up to 1,000 backfilled REST trades. Minute and above are seeded from Coinbase's official REST OHLCV.
- At 5M/15M intervals the 60 s settlement band is narrower than one bar and isn't drawn. Use 1M or finer.
- Server clock offset vs Kalshi comes from HTTP `Date` headers, so it's accurate to about ±1 s.
- Bot-activity overlays aren't implemented: there was no verified event schema to draw from.
