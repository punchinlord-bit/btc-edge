"""Squid — real-time manual Kalshi trade mirror (isolated async SQLite store)."""

__all__: list[str] = []

#: Process-wide Squid DB readiness state, exposed by ``/api/health`` so the engine
#: never reports "ok" while Squid's store is un-initialized or failed. One of
#: ``"disabled"`` (feature off) | ``"ready"`` | ``"failed"``.
_squid_db_status: str = "disabled"


def set_squid_db_status(status: str) -> None:
    global _squid_db_status
    _squid_db_status = str(status or "disabled").strip().lower()


def get_squid_db_status() -> str:
    return _squid_db_status


__all__.extend(["set_squid_db_status", "get_squid_db_status"])

