"""Concurrent multi-source feed & telemetry collectors for the @anchor15 pipeline.

Every adapter is fault-isolated: a 429/5xx/malformed-XML/missing-timestamp in one
source is logged, backed off, and skipped — never propagated into the collector
daemon or the Black Pearl Mini App chart server.
"""
