"""Unified multi-tenant account tree (Admin root -> Partner-status members).

* :mod:`btc_edge.accounts.tenant_tree` - the authoritative tenant store, tier
  capability matrix and ``get_eligible_tenants(lane)`` fan-out query.
* :mod:`btc_edge.accounts.access_control` - zero-trust RBAC (admin global view
  vs. partner sandbox scoped to the caller's own tenant).
* :mod:`btc_edge.accounts.provisioning` - HMAC-verified paid-member webhook,
  signed Telegram activation tokens and tier lifecycle.
"""
