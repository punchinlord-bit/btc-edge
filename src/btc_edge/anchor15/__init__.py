"""@anchor15bot — 15-minute BTC & Kalshi intelligence pipeline.

Collects 15m BTC market/index context (KXBTC15M window metadata, floor strike,
close time, spot/index basis, spread/liquidity health, and Thursday 03:00-05:00 ET
window-rollover awareness) plus high-signal macro/news/X updates and curated
article/YouTube digests — with strict deduplication, source timestamps and
staleness rejection. Every signal is gated on net expected edge AFTER modeled
Kalshi fees + spread/slippage before it is marked actionable, and real-time 15m
alerts are kept separate from scheduled article/YouTube digests posted via
``@anchor15bot``.
"""
