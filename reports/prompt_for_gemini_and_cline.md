# Self-Healing Prompt for Gemini / Cline

> Paste this entire document into Gemini (architectural review) or Cline (immediate execution). It contains exact telemetry and counterfactual evidence.

## Mission

Fix the BTC-Edge 15m binary options engine's negative expectancy. The evidence below is pre-computed; act on it.

## Telemetry

- Windows replayed: 512
- Realized PnL: $-496.9516
- Avg maker fill rate: 78.67%
- Outcome base rate: 328 up / 184 down

## Counterfactual matrix winners

- `ai_arbiter` [medium_regime]: win_rate=54.1% expectancy=+0.0623 R:R=1.08
- `ai_arbiter` [long_term]: win_rate=52.8% expectancy=+0.0533 R:R=1.10
- `inverse_all` [long_term]: win_rate=47.2% expectancy=-0.0020 R:R=1.11
- `inverse_all` [medium_regime]: win_rate=45.9% expectancy=-0.0197 R:R=1.09
- `momentum_break` [medium_regime]: win_rate=30.0% expectancy=-0.1913 R:R=1.01

## PROMOTE_READY exit parameters (beat baseline on Train AND OOS)

- (none met the anti-overfitting gate this cycle)

## 5-window regime: HIGH_VOL_TREND

- T+1: HIGH_VOL_TREND — ride trends, avoid fading
- T+2: HIGH_VOL_TREND — ride trends, avoid fading
- T+3: HIGH_VOL_TREND — ride trends, avoid fading
- T+4: HIGH_VOL_TREND — ride trends, avoid fading
- T+5: HIGH_VOL_TREND — ride trends, avoid fading

## Recommended action

1. Adopt the top PROMOTE_READY exit parameters only if it cleared the anti-overfitting gate on BOTH the train and OOS splits with >=30 trades.
2. Replace the live maker offset with the forecaster's playbook for the current regime.
3. Re-run the engine and the learning-engine test suite after any change.
