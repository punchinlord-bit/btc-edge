# Battle for the Caribbean — bottom-left quadrant

Read-only cinematic visualization of the active Kalshi **KXBTC15M** contract. It replaces the
old "15M BTC Tactical Radar" iframe in the bottom-left panel. It has no code path to any
trading, wallet or execution system.

## Files
| File | Purpose |
|---|---|
| `deploy/blackpearl_relay/static/naval_battle.html` | Panel page (header, scene, chart, footer) |
| `static/js/naval-battle/market-engine.js` | Pure state engine: vol-adjusted states, hysteresis, territory, phases, strike verification, settlement gating |
| `static/js/naval-battle/data-feed.js` | Coinbase WS + relay telemetry + Kalshi strike lookup + settlement polling; `?sim=1` dev simulation |
| `static/js/naval-battle/price-chart.js` | Strike-centred, expand-only financial chart (independent canvas + loop) |
| `static/js/naval-battle/battle-art.js` | Original procedural art: ships, sails, flags, sky, sprites, articulated character rigs |
| `static/js/naval-battle/battle-scene.js` | Choreography (per-character FSM, duels, muskets, cannons, boarding, grenades), effects, lighting, quality tiers |
| `static/js/naval-battle/main.js` | Wiring, HUD, quality selector, visibility suspension, cleanup |
| `battle_settlement.py` + `/api/kalshi-settlement` in `server.py` | Read-only official result lookup (public Kalshi market endpoint) |
| `tests_js/naval_battle_engine.test.js` | `node --test` — 15 engine tests |
| `tests_js/test_battle_settlement.py` | settlement parser tests (stdlib) |

## Market mapping
* Distance = reference price − official Kalshi strike. Reference = Coinbase BTC-USD (labelled **PROXY**);
  falls back to the engine reference if Coinbase is down (labelled). Never labelled BRTI.
* z = distance / (σ₁ₛ·√clamp(seconds left, 30, 300)), σ₁ₛ = realised RMS of 1-second moves (5-min lookback).
* Contested |z|<0.35 · Advantage ≥0.35 (keep ≥0.20) · Dominance ≥1.25 (keep ≥0.95) · 4 s minimum dwell before
  escalating · a state can never favour the side that is on the wrong side of the strike.
* Victory animations only after `/api/kalshi-settlement` returns an **official** yes/no for that exact ticker.

## Strike verification
Official if the relay's direct Kalshi lookup (`/api/kraken-strikes?series=KXBTC15M`) shows exactly one strike
for the active window, cross-checked against engine telemetry (mismatch / different-contract warnings shown).
An engine TWAP or ticker-less strike is shown as **UNOFFICIAL**. Stale telemetry with no Kalshi lookup → no strike.

## Stale-strike root cause (old radar)
In kiosk mode the old radar fetched `/api/btc-15m/telemetry` once at load and afterwards only from its
background worker when the tab was hidden or stalled. With a visible, healthy page the telemetry was never
refreshed, went stale after 6 s, and the strike fell back to "AUTO (spot at page load)" → "STRIKE STALE – STAND DOWN".
The new panel polls every second. (Separately: the local engine's `/ws/telemetry` frame has no `age_ms`, so the old
radar always treated it as stale on the local host too.)

## URL params
`?kiosk=1` public mode · `?sim=1&speed=10&scenario=bull|bear|swing` labelled dev simulation · `?q=LOW|MEDIUM|HIGH|CINEMATIC|AUTO` · `?perf=1` stats.

## Asset production manifest (for a true painted / skeletal upgrade)
Current art is original procedural vector rendering (Canvas 2D). It is coherent and fully animated, but it is
stylised — not painted, photoreal or 3D game-asset quality. No image-generation or asset pipeline was available in
this environment. To reach the "premium game" bar, commission these and drop them into the existing slots
(`ShipArt.build`, `SailSet`, `drawCharacter`, sprite pools):

1. **Ships (×2)** — 2.5D painted hull/deck layers at 3/4 elevated view, 2400×900 px, separate `back` (deck, far bulwark),
   `rig` (masts, yards), `front` (hull side, near rail) PNG layers matching `ShipArt` layering; damage overlays ×3.
2. **Sails** — 9 per ship (3 masts × course/topsail/topgallant), intact + damaged, 512×320 px, alpha.
3. **Characters** — Spine/DragonBones skeletal rigs, ~256 px tall source: pirate captain, first mate, 4 pirate variants,
   RN captain, RN lieutenant, marine, sailor. Animations: idle, walk, run, backpedal, slash, thrust, overhead, block,
   parry, aim, fire, reload, pistol, throw, ram, linstock, carry, repair, haul, command, rally, celebrate, stagger,
   fall/sit, recover, duck, kneel-aim, rope-swing, climb.
4. **Weapons atlas** — cutlass, naval sword, boarding axe, pike, musket (+bayonet), pistol, rammer, linstock, grenade.
5. **FX atlases** — black-powder smoke (16-frame flipbook ×3), muzzle flash ×4, cannon blast ×2, grenade blast, splash,
   fire loop, sparks, splinters.
6. **Environment** — night sky plate with clouds, moon, distant island/fort, ocean normal map (if moving to WebGL/PixiJS).
Rendering budget measured today is ~2 ms/frame, leaving headroom for PixiJS + atlases.
