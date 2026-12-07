# BTC-Edge 12-Hour Learning Audit

- **Generated:** 1796641256 (epoch)
- **Vault windows:** 512
- **Realized PnL (vault):** $-496.9516
- **Outcome base rate:** 328 up / 184 down
- **Avg maker fill rate:** 78.67%

## Counterfactual strategy matrix (maker $0 fee)

### ai_arbiter
- long_term: n=199 win_rate=52.8% expectancy=+0.0533 R:R=1.10 total=+10.61
- medium_regime: n=183 win_rate=54.1% expectancy=+0.0623 R:R=1.08 total=+11.39
- short_12h: no samples

### momentum_break
- long_term: n=31 win_rate=29.0% expectancy=-0.1985 R:R=1.01 total=-6.16
- medium_regime: n=30 win_rate=30.0% expectancy=-0.1913 R:R=1.01 total=-5.74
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
- medium_regime: n=183 win_rate=45.9% expectancy=-0.0197 R:R=1.09 total=-3.61
- short_12h: no samples

## Walk-forward exit grid (top 5 by OOS expectancy)


## Ground-truth validators (objective)

- Out-of-sample Brier Skill Score: 0.0757
- Expected Calibration Error: 0.0157
- 5s post-fill markout: 0.0000
- Edge capture ratio: 3.6893

## 5-window regime forecast: HIGH_VOL_TREND

- T+1 @ 1796642100: HIGH_VOL_TREND — ride trends, avoid fading
- T+2 @ 1796643000: HIGH_VOL_TREND — ride trends, avoid fading
- T+3 @ 1796643900: HIGH_VOL_TREND — ride trends, avoid fading
- T+4 @ 1796644800: HIGH_VOL_TREND — ride trends, avoid fading
- T+5 @ 1796645700: HIGH_VOL_TREND — ride trends, avoid fading
