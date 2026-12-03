# Self-Healing Prompt for Gemini / Cline

> Paste this entire document into Gemini (architectural review) or Cline (immediate execution). It contains exact telemetry and counterfactual evidence.

## Mission

Fix the BTC-Edge 15m binary options engine's negative expectancy. The evidence below is pre-computed; act on it.

## Telemetry

- Windows replayed: 453
- Realized PnL: $-451.8856
- Avg maker fill rate: 78.67%
- Outcome base rate: 296 up / 157 down

## Counterfactual matrix winners

- `ai_arbiter` [long_term]: win_rate=52.8% expectancy=+0.0533 R:R=1.10
- `ai_arbiter` [medium_regime]: win_rate=52.8% expectancy=+0.0533 R:R=1.10
- `inverse_all` [long_term]: win_rate=47.2% expectancy=-0.0020 R:R=1.11
- `inverse_all` [medium_regime]: win_rate=47.2% expectancy=-0.0020 R:R=1.11
- `momentum_break` [long_term]: win_rate=29.0% expectancy=-0.1985 R:R=1.01

## PROMOTE_READY exit parameters (beat baseline on Train AND OOS)

- (none met the anti-overfitting gate this cycle)

## 5-window regime: CHOP_MEAN_REVERT

- T+1: CHOP_MEAN_REVERT — passive maker bids, fade retail
- T+2: CHOP_MEAN_REVERT — passive maker bids, fade retail
- T+3: CHOP_MEAN_REVERT — passive maker bids, fade retail
- T+4: CHOP_MEAN_REVERT — passive maker bids, fade retail
- T+5: CHOP_MEAN_REVERT — passive maker bids, fade retail

## Recommended action

1. **Optimize Trading Strategy**: Review and refine the trading strategy based on the current forecast regime (CHOP_MEAN_REVERT). Consider adjusting parameters or switching to a more suitable strategy that aligns better with the current market conditions.

2. **Increase Promotional Efforts**: Since the `promote_ready` list is empty, there is an opportunity to increase promotional activities to attract more traders. Develop and execute a targeted promotion plan to increase the number of active traders and potentially improve the `avg_maker_fill_rate`.

3. **Enhance Market Analysis**: Improve the quality and frequency of market analysis to better predict market movements. Utilize advanced analytics and machine learning models to enhance the accuracy of the `forecast_regime` and `avg_maker_fill_rate`, thereby reducing the negative PNL.
