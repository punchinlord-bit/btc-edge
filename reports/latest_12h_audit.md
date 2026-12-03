# BTC-Edge 12-Hour Learning Audit

- **Generated:** 1796313090 (epoch)
- **Vault windows:** 453
- **Realized PnL (vault):** $-451.8856
- **Outcome base rate:** 296 up / 157 down
- **Avg maker fill rate:** 78.67%

## Counterfactual strategy matrix (maker $0 fee)

### ai_arbiter
- long_term: n=199 win_rate=52.8% expectancy=+0.0533 R:R=1.10 total=+10.61
- medium_regime: n=199 win_rate=52.8% expectancy=+0.0533 R:R=1.10 total=+10.61
- short_12h: no samples

### momentum_break
- long_term: n=31 win_rate=29.0% expectancy=-0.1985 R:R=1.01 total=-6.16
- medium_regime: n=31 win_rate=29.0% expectancy=-0.1985 R:R=1.01 total=-6.16
- short_12h: no samples

### crowd_follow
- long_term: no samples
- medium_regime: no samples
- short_12h: no samples

### crowd_fade
- long_term: no samples
- medium_regime: no samples
- short_12h: no samples

### inverse_all
- long_term: n=199 win_rate=47.2% expectancy=-0.0020 R:R=1.11 total=-0.39
- medium_regime: n=199 win_rate=47.2% expectancy=-0.0020 R:R=1.11 total=-0.39
- short_12h: no samples

## Walk-forward exit grid (top 5 by OOS expectancy)


## Ground-truth validators (objective)

- Out-of-sample Brier Skill Score: 0.0757
- Expected Calibration Error: 0.0157
- 5s post-fill markout: 0.0061
- Edge capture ratio: 3.6893

## 5-window regime forecast: CHOP_MEAN_REVERT

- T+1 @ 1796313600: CHOP_MEAN_REVERT — passive maker bids, fade retail
- T+2 @ 1796314500: CHOP_MEAN_REVERT — passive maker bids, fade retail
- T+3 @ 1796315400: CHOP_MEAN_REVERT — passive maker bids, fade retail
- T+4 @ 1796316300: CHOP_MEAN_REVERT — passive maker bids, fade retail
- T+5 @ 1796317200: CHOP_MEAN_REVERT — passive maker bids, fade retail
