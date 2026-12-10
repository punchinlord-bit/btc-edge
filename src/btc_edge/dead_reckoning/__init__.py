"""THE BLACK PEARL — Dead Reckoning Terminal.

Read-only Bitcoin market-intelligence terminal for Kalshi's 15-minute BTC
markets (series ``KXBTC15M``). Kalshi is the primary market; the official
settlement reference is the CF Benchmarks Bitcoin Real-Time Index (BRTI),
obtained through Kalshi's authenticated CF Benchmarks passthrough; Coinbase
BTC-USD is a separately labelled secondary feed.

Nothing in this package places, modifies or cancels orders.
"""

__all__ = ["models", "candles", "feed_health", "contracts", "lead_lag", "service"]
