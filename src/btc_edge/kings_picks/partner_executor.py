"""RETIRED: the singular hardcoded partner wallet slot was removed.

Every paying member now runs on the unified Partner-status tenant tree
(:mod:`btc_edge.accounts.tenant_tree`) and is fanned out by
``get_eligible_tenants(lane)``. This module survives ONLY because the
burn-in-frozen Shark trading loop still imports :func:`build_partner_client`
for its legacy mirror path; returning ``None`` makes that path a guaranteed
no-op (it returns before touching any wallet).
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

#: Marker for audits/tests: the singular partner wallet can never be built.
PARTNER_SLOT_RETIRED = True


def build_partner_client() -> Any | None:
    """Always ``None``: the retired partner slot has no client and never trades."""
    logger.debug("build_partner_client: partner slot retired; no client built")
    return None


__all__ = ["PARTNER_SLOT_RETIRED", "build_partner_client"]
