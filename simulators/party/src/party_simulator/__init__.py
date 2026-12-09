"""party-simulator — the customer source of truth stand-in (add-party-account).

ADR-0008 shape: a standalone deployable unit with its own HTTP API, ephemeral
run state in a simulator-owned DynamoDB single table, and an admin-protected
``/_sim/party/*`` control API. The vendor-style data API (``/customers``,
``/partyRoles``, ``/billingAccounts``) is unauthenticated — it stands in for a
real source-of-truth API reachable over the public internet (design D8,
flagged for the security reviewer).
"""

__version__ = "0.1.0"
